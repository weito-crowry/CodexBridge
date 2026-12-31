from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx2 as httpx
import pytest

from codex_bridge.activity import ActivityStore
from codex_bridge.server import create_app
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows import debug_api
from codex_bridge.workflows.contracts import sha256_json
from codex_bridge.workflows.debug_profiles import DebugProfileStore
from codex_bridge.workflows.execution_checkpoints import (
    EvidenceReference,
    ExecutionCheckpointStore,
    VersionedControlPayload,
)
from codex_bridge.workflows.mcp_response import _MCP_FRAMING_BYTES, MAX_MCP_RESPONSE_BYTES
from codex_bridge.workflows.service import WorkflowService
from tests.test_workflow_data_inspector import _invocation
from tests.test_workflow_debug_profiles import _legacy_profile, _pin
from tests.test_workflow_mcp import _TOKEN, FakeRuntime, _config, _mcp_client
from tests.test_workflow_recovery_analyzer import (
    _logical_snapshot,
    _ped_binding,
    _strict_run,
)
from tests.test_workflows_api import FakeBridge, FakeWorkerManager

_BASE = "/ui-api/control/workflow-debug/"
_AUTH = {"authorization": f"Bearer {_TOKEN}"}


async def test_debug_http_and_mcp_share_values_and_profile_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _strict_run(tmp_path)
    manager = FakeWorkerManager(run.state_root, run.workspace)
    service = WorkflowService(manager, codex_bridge_port=18001)
    config = _config(tmp_path, ("read", "write", "execute"))
    ui = create_ui_app(FakeBridge(), ActivityStore(), config, workflow_service=service)
    runtime = FakeRuntime(service)
    app = create_app(config, runtime_factory=lambda _: runtime)
    binding = _ped_binding(run)
    request = {"run_id": binding.run_id, "workflow_id": binding.workflow_id}
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ui, client=("127.0.0.1", 4567)),
            base_url="http://localhost",
        ) as http,
        _mcp_client(app) as mcp,
    ):
        assert (await http.post(_BASE + "invocations", json=request)).status_code == 403
        assert (
            await http.post(
                _BASE + "invocations",
                headers={**_AUTH, "origin": "https://example.com"},
                json=request,
            )
        ).status_code == 403
        http.headers.update(_AUTH)
        missing_checkpoint = await http.post(_BASE + "invocations", json=request)
        assert missing_checkpoint.status_code == 404
        assert missing_checkpoint.json() == {"error": "debug_checkpoint_missing"}
        ped = ExecutionCheckpointStore.initialize_new_database(run.run_directory, binding)
        node = _invocation(run)
        ped.append_pre(node, effective_input=None, variables={"count": 1}, input_origin="EXECUTED")
        terminal = {
            "scope_node_pointer": "/do",
            "task_index": None,
            "node_pointer": None,
            "scope_terminal": True,
        }
        ped.append_post(
            node,
            effective_output={"ok": True},
            variables={"count": 1},
            control=VersionedControlPayload(
                1,
                {
                    "state": "after_branch",
                    "scope": node.scope,
                    "scope_node_pointer": "/do",
                    "task_index": 0,
                    "node_pointer": node.node_pointer,
                    "task_ordinal": node.ordinal,
                    "next_position": terminal,
                },
            ),
            next_position=terminal,
            output_origin="EXECUTED",
            evidence_refs=(
                EvidenceReference("agent-result", {"invocation_id": "agent-invocation"}, "a" * 64),
                EvidenceReference(
                    "agent-result", {"invocation_id": "agent-invocation-2"}, "b" * 64
                ),
            ),
        )
        listing = await http.post(_BASE + "invocations", json=request)
        assert listing.status_code == 200
        assert listing.headers["cache-control"] == "no-store"
        result = await mcp.call_tool("workflow_invocations_list", request)
        assert result.structured_content == listing.json()
        detail = dict(request, invocation=listing.json()["items"][0])
        response = await http.post(_BASE + "inspect", json=detail)
        assert response.status_code == 200
        assert response.json()["pre"]["present"]
        assert response.json()["pre"]["value"] is None
        assert "variables" not in response.json()["pre"]
        result = await mcp.call_tool("workflow_invocation_get", detail)
        assert result.structured_content == response.json()
        with_vars = await mcp.call_tool(
            "workflow_invocation_get", dict(detail, include_variables=True)
        )
        assert with_vars.structured_content["pre"]["variables"]["value"] == {"count": 1}
        profile = {"definition_id": node.definition_id, "profile_id": "main"}
        save = dict(
            profile,
            definition_revision=1,
            expected_revision=0,
            mutation_id="save-001",
            change={"action": "import", "source": response.json()["post"]["source"]},
        )
        created = await mcp.call_tool("workflow_debug_profile_save", save)
        assert created.structured_content["revision"] == 1
        assert "pins" not in created.structured_content
        assert (await http.post(_BASE + "save", json=save)).json() == created.structured_content
        conflict = await http.post(_BASE + "save", json=dict(save, mutation_id="another"))
        assert conflict.status_code == 409
        history = await mcp.call_tool("workflow_debug_profiles_list", profile)
        assert history.structured_content == {"items": [created.structured_content]}
        fetched = await http.post(_BASE + "profile", json=profile)
        assert next(iter(fetched.json()["pins"].values()))["value"] == {"ok": True}
        assert (
            await mcp.call_tool("workflow_debug_profile_get", profile)
        ).structured_content == fetched.json()
        preview_request = {
            **request,
            "profile_id": profile["profile_id"],
            "profile_revision": 1,
            "mode": "single",
            "invocation": listing.json()["items"][0],
        }
        databases = sorted(run.state_root.rglob("*.sqlite"))
        before_preview = {path: _logical_snapshot(path) for path in databases}
        preview = await http.post(_BASE + "preview", json=preview_request)
        assert preview.status_code == 200
        assert preview.json()["items"][0]["action"] == "skip_candidate"
        assert len(preview.json()["preview_digest"]) == 64
        assert (
            await mcp.call_tool("workflow_execution_preview", preview_request)
        ).structured_content == preview.json()
        assert before_preview == {path: _logical_snapshot(path) for path in databases}
        analysis = SimpleNamespace(
            binding_status="verified",
            evidence=[
                SimpleNamespace(
                    evidence_type="agent_saved_text",
                    execution_id=binding.execution_id,
                    node_pointer=node.node_pointer,
                    invocation_id="agent-invocation",
                    digest_sha256="a" * 64,
                ),
                SimpleNamespace(
                    evidence_type="agent_saved_text",
                    execution_id=binding.execution_id,
                    node_pointer=node.node_pointer,
                    invocation_id="agent-invocation-2",
                    digest_sha256="b" * 64,
                ),
            ],
            agent_reparses=[
                SimpleNamespace(
                    invocation_id="agent-invocation",
                    status="verified",
                    reason_code=None,
                    response_format="json",
                    parse_kind="json",
                    stored_result_matches=True,
                ),
                SimpleNamespace(
                    invocation_id="agent-invocation-2",
                    status="verified",
                    reason_code=None,
                    response_format="json",
                    parse_kind="json",
                    stored_result_matches=True,
                ),
            ],
        )

        class _Analyzer:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                pass

            def analyze(self, *_args: object, **_kwargs: object) -> object:
                return analysis

        monkeypatch.setattr(debug_api, "RecoveryAnalyzer", _Analyzer)
        before_reparse = {path: _logical_snapshot(path) for path in databases}
        reparse = await http.post(_BASE + "reparse", json=detail)
        assert reparse.status_code == 200
        assert reparse.json()["status"] == "verified"
        assert reparse.json()["items"] == [
            {
                "status": "verified",
                "reason_code": None,
                "response_format": "json",
                "parse_kind": "json",
                "stored_result_matches": True,
            },
            {
                "status": "verified",
                "reason_code": None,
                "response_format": "json",
                "parse_kind": "json",
                "stored_result_matches": True,
            },
        ]
        assert (
            await mcp.call_tool("workflow_agent_saved_text_reparse", detail)
        ).structured_content == reparse.json()
        assert "saved raw" not in reparse.text.lower()
        assert before_reparse == {path: _logical_snapshot(path) for path in databases}
        analysis.agent_reparses[1].status = "unverified"
        analysis.agent_reparses[1].reason_code = "agent_reparse_status_future_value"
        unknown_agent_status = await http.post(_BASE + "reparse", json=detail)
        assert unknown_agent_status.status_code == 200
        assert unknown_agent_status.json()["status"] == "unavailable"
        assert unknown_agent_status.json()["reason_code"] == "agent_reparse_status_unrecognized"
        assert [item["status"] for item in unknown_agent_status.json()["items"]] == [
            "verified",
            "unverified",
        ]
        for binding_status in ("unverified", "inconsistent"):
            analysis.binding_status = binding_status
            unknown_binding_status = await http.post(_BASE + "reparse", json=detail)
            assert unknown_binding_status.status_code == 200
            assert unknown_binding_status.json()["status"] == "unavailable"
            assert (
                unknown_binding_status.json()["reason_code"] == "agent_reparse_status_unrecognized"
            )
            assert [item["status"] for item in unknown_binding_status.json()["items"]] == [
                binding_status,
                binding_status,
            ]
        analysis.binding_status = "verified"
        for known_status in ("mismatch", "unavailable", "unsupported", "missing"):
            analysis.agent_reparses[1].status = known_status
            analysis.agent_reparses[1].reason_code = f"agent_saved_{known_status}"
            known_failure = await http.post(_BASE + "reparse", json=detail)
            assert known_failure.json()["status"] == known_status
            assert known_failure.json()["reason_code"] == f"agent_saved_{known_status}"
        analysis.agent_reparses[1].status = "verified"
        analysis.agent_reparses[1].reason_code = None
        stale_start = {
            **preview_request,
            "client_request_id": "stale-preview-request",
            "expected_preview_digest": "0" * 64,
        }
        stale_http = await http.post(_BASE + "start", json=stale_start)
        assert stale_http.status_code == 409
        assert stale_http.json() == {"error": "debug_preview_stale"}
        assert (
            await mcp.call_tool("workflow_execution_start", stale_start)
        ).structured_content == stale_http.json()
        assert manager.start_calls == []
        legacy_start = {
            **preview_request,
            "workflow_id": "other",
            "client_request_id": "legacy-start",
        }
        assert (
            await mcp.call_tool("workflow_execution_start", legacy_start)
        ).structured_content == {"error": "debug_unsupported"}
        assert manager.start_calls == []
        mismatch = await http.post(_BASE + "invocations", json=dict(request, workflow_id="other"))
        assert mismatch.status_code == 409
        invalid = await http.post(
            _BASE + "save", json=dict(save, change={"action": "bad", "value": "private"})
        )
        assert invalid.status_code == 409
        assert "private" not in invalid.text
        assert (
            await http.post(
                _BASE + "save",
                content='{"a":1,"a":2}',
                headers={"content-type": "application/json"},
            )
        ).status_code == 400
        object.__setattr__(config, "workflow_mcp_permissions", ())
        for tool, args in (
            ("workflow_invocation_get", detail),
            ("workflow_execution_preview", preview_request),
            ("workflow_agent_saved_text_reparse", detail),
            ("workflow_execution_start", stale_start),
            ("workflow_debug_profile_metadata", profile),
            ("workflow_debug_profile_save", save),
        ):
            denied = await mcp.call_tool(tool, args)
            assert denied.structured_content == {"error": "workflow_permission_denied"}
        assert manager.start_calls == []


@pytest.mark.parametrize("permissions", [(), ("read",), ("write",), ("execute",)])
def test_catalog_respects_separate_permissions(
    tmp_path: Path, permissions: tuple[str, ...]
) -> None:
    app = create_app(_config(tmp_path, permissions), runtime_factory=lambda _: FakeRuntime())
    names = {t.name for t in app.state.mcp_server._tool_manager.list_tools()}
    for name in (
        "workflow_invocations_list",
        "workflow_invocation_get",
        "workflow_execution_preview",
        "workflow_agent_saved_text_reparse",
        "workflow_debug_profiles_list",
        "workflow_debug_profile_get",
        "workflow_debug_profile_metadata",
    ):
        assert (name in names) == ("read" in permissions)
    assert ("workflow_debug_profile_save" in names) == ("write" in permissions)
    assert ("workflow_execution_start" in names) == ("execute" in permissions)


async def test_debug_oversize_and_invalid_payloads_do_not_echo_values(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    manager = FakeWorkerManager(run.state_root, run.workspace)
    service = WorkflowService(manager, codex_bridge_port=18001)
    profile = {"definition_id": _invocation(run).definition_id, "profile_id": "main"}
    value = "private" * 11000
    save = dict(
        profile, definition_revision=1, expected_revision=0, mutation_id="id", change=_pin(value)
    )
    result = await service.workflow_debug("save", save)
    assert result == {"error": "debug_profile_too_large"}
    assert not (run.state_root / "debug_profiles.sqlite").exists()
    assert await service.workflow_debug(
        "save", dict(save, mutation_id="new", change=_pin(value * 2))
    ) == {"error": "debug_invalid"}
    assert manager.start_calls == []


async def test_debug_save_at_mcp_wire_boundary_and_cumulative_rejection(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    service = WorkflowService(
        FakeWorkerManager(run.state_root, run.workspace), codex_bridge_port=18001
    )
    config = _config(tmp_path, ("read", "write"))
    ui = create_ui_app(FakeBridge(), ActivityStore(), config, workflow_service=service)
    app = create_app(config, runtime_factory=lambda _: FakeRuntime(service))
    profile = {"definition_id": _invocation(run).definition_id, "profile_id": "main"}
    draft = dict(profile, definition_revision=1, expected_revision=0, mutation_id="first")
    prefix = '日本語"\\\n'
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ui), base_url="http://localhost", headers=_AUTH
        ) as http,
        _mcp_client(app) as mcp,
    ):
        saved = await http.post(_BASE + "save", json=dict(draft, change=_pin(prefix)))
        assert saved.status_code == 200
        baseline = await mcp.call_tool("workflow_debug_profile_get", profile)
        budget = MAX_MCP_RESPONSE_BYTES - _MCP_FRAMING_BYTES
        remaining = budget - len(baseline.model_dump_json(by_alias=True).encode("utf-8"))
        # Newline costs five bytes across structured JSON and the escaped text copy.
        if remaining % 2:
            prefix += "\n"
            remaining -= 5
        value = prefix + "x" * (remaining // 2)
        key = sha256_json(_pin()["address"])
        change = {"action": "edit", "key": key, "value": value[:-2] + "\n"}
        # The origin changes from MANUAL to EDITED, which take the same space.
        edit = dict(draft, expected_revision=1, mutation_id="boundary")
        rejected = await http.post(_BASE + "save", json=dict(edit, change=change))
        assert rejected.status_code == 413
        assert rejected.json() == {"error": "debug_profile_too_large"}
        assert (
            await http.post(_BASE + "profile", json=profile)
        ).json() == baseline.structured_content
        change["value"] = value
        accepted = await mcp.call_tool("workflow_debug_profile_save", dict(edit, change=change))
        assert accepted.structured_content["revision"] == 2
        full = await mcp.call_tool("workflow_debug_profile_get", profile)
        assert len(full.model_dump_json(by_alias=True).encode("utf-8")) == budget
        assert full.structured_content["pins"][key]["value"] == value
        assert (await http.post(_BASE + "profile", json=profile)).json() == full.structured_content
        extra = _pin(None)
        extra["address"]["kind"] = "PRE"
        rejected = await mcp.call_tool(
            "workflow_debug_profile_save",
            dict(draft, expected_revision=2, mutation_id="cumulative", change=extra),
        )
        assert rejected.structured_content == {"error": "debug_profile_too_large"}
        history = await http.post(_BASE + "profiles", json=profile)
        assert [item["revision"] for item in history.json()["items"]] == [2, 1]


async def test_debug_import_capacity_and_legacy_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _strict_run(tmp_path)
    node = _invocation(run)
    binding = _ped_binding(run)
    ped = ExecutionCheckpointStore.initialize_new_database(run.run_directory, binding)
    ped.append_pre(node, effective_input=None, input_origin="EXECUTED")
    ped.append_post(node, effective_output="imported" * 6000, output_origin="EXECUTED")
    service = WorkflowService(
        FakeWorkerManager(run.state_root, run.workspace), codex_bridge_port=18001
    )
    config = _config(tmp_path, ("read", "write"))
    ui = create_ui_app(FakeBridge(), ActivityStore(), config, workflow_service=service)
    app = create_app(config, runtime_factory=lambda _: FakeRuntime(service))
    profile = {"definition_id": node.definition_id, "profile_id": "main"}
    imported = {**profile, "profile_id": "import"}
    draft = dict(imported, definition_revision=1, expected_revision=0, mutation_id="import")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ui), base_url="http://localhost", headers=_AUTH
        ) as http,
        _mcp_client(app) as mcp,
    ):
        target = {"workflow_id": binding.workflow_id, "run_id": binding.run_id}
        row = (await http.post(_BASE + "invocations", json=target)).json()["items"][0]
        data = (await http.post(_BASE + "inspect", json=dict(target, invocation=row))).json()
        change = {"action": "import", "source": data["post"]["source"]}
        rejected = await mcp.call_tool("workflow_debug_profile_save", dict(draft, change=change))
        assert rejected.structured_content == {"error": "debug_profile_too_large"}
        assert (await http.post(_BASE + "profiles", json=imported)).json() == {"items": []}
        change["value"] = "smaller"
        assert (await http.post(_BASE + "save", json=dict(draft, change=change))).status_code == 200

        # A legacy head exceeds both HTTP and MCP read budgets.
        store = DebugProfileStore(run.state_root, (str(run.workspace),))
        legacy_changes = []
        for ordinal in range(1, 5):
            pin = _pin("private" * 14500)
            pin["address"]["ordinal"] = ordinal
            legacy_changes.append(pin)
        _legacy_profile(store, node.definition_id, monkeypatch, *legacy_changes)
        legacy_head = store.get(node.definition_id, "main")
        too_large = await http.post(_BASE + "profile", json=profile)
        assert too_large.status_code == 413
        assert too_large.json() == {"error": "response_too_large"}
        reply = await mcp.call_tool("workflow_debug_profile_get", profile)
        assert reply.structured_content == {"error": "response_too_large"}
        metadata = await mcp.call_tool("workflow_debug_profile_metadata", profile)
        assert metadata.structured_content["revision"] == 4
        keys = [sha256_json(pin["address"]) for pin in legacy_changes]
        assert set(metadata.structured_content["pin_keys"]) == set(keys)
        assert "private" not in str(metadata.content)
        tail = await mcp.call_tool(
            "workflow_debug_profile_metadata", dict(profile, revision=4, offset=1)
        )
        assert tail.structured_content["pin_keys"] == metadata.structured_content["pin_keys"][1:]
        assert tail.structured_content["next_offset"] is None
        found = await http.post(_BASE + "profile_metadata", json=dict(profile, pin_keys=[keys[0]]))
        assert found.json()["pin_keys"] == keys[:1]
        assert "private" not in found.text
        address_only = await mcp.call_tool(
            "workflow_invocation_get", dict(target, invocation=row, address_only=True)
        )
        assert address_only.structured_content == {"address": data["address"]}

        draft = dict(profile, definition_revision=1, expected_revision=4, mutation_id="grow")
        growing = _pin("private" * 14600)
        refused = await http.post(
            _BASE + "save",
            json=dict(draft, change={"action": "edit", "key": keys[0], "value": growing["value"]}),
        )
        assert refused.json() == {"error": "debug_profile_too_large"}
        assert store.get(node.definition_id, "main") == legacy_head
        for revision, change in enumerate(
            [
                {"action": "remove", "key": keys[0]},
                {"action": "edit", "key": keys[1], "value": "fixed"},
                {"action": "remove", "key": keys[2]},
                {"action": "edit", "key": keys[3], "value": "smaller"},
            ],
            start=4,
        ):
            saved = await http.post(
                _BASE + "save",
                json=dict(
                    draft, expected_revision=revision, mutation_id=str(revision), change=change
                ),
            )
            assert saved.status_code == 200
            assert saved.json()["revision"] == revision + 1
            if revision == 4:
                assert (await http.post(_BASE + "profile", json=profile)).status_code == 413
        fixed = await mcp.call_tool("workflow_debug_profile_get", profile)
        assert set(fixed.structured_content["pins"]) == {keys[1], keys[3]}
        assert fixed.structured_content["pins"][keys[1]]["value"] == "fixed"
        assert fixed.structured_content["pins"][keys[3]]["value"] == "smaller"
        assert store.get(node.definition_id, "main", 4) == legacy_head
