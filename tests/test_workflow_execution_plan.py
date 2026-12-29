from __future__ import annotations

from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codex_bridge.workflows.contracts import parse_strict_json
from codex_bridge.workflows.debug_api import WorkflowDebugService
from codex_bridge.workflows.debug_pins import DebugPins
from codex_bridge.workflows.debug_profiles import DebugProfileStore
from codex_bridge.workflows.execution_checkpoints import (
    EvidenceReference,
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
    VersionedControlPayload,
)
from codex_bridge.workflows.execution_plan import WorkflowExecutionPlanner
from codex_bridge.workflows.recovery_analyzer import RecoveryAnalyzer
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from tests.test_workflow_data_inspector import _invocation
from tests.test_workflow_recovery_analyzer import (
    _logical_snapshot,
    _ped_binding,
    _strict_run,
)


def _target(run: Any) -> dict[str, str]:
    return {
        "workflow_id": run.manifest["workflow_id"],
        "run_id": run.manifest["run_id"],
    }


def _address(identity: NodeInvocationIdentity, kind: str) -> dict[str, Any]:
    return {
        "calls": [],
        "node_pointer": identity.node_pointer,
        "iteration_vector": list(identity.iteration_vector),
        "scope": identity.scope,
        "ordinal": identity.ordinal,
        "kind": kind,
    }


def _control(
    identity: NodeInvocationIdentity, next_position: dict[str, Any]
) -> VersionedControlPayload:
    return VersionedControlPayload(
        version=1,
        state={
            "state": "after_branch",
            "scope": identity.scope,
            "scope_node_pointer": "/do",
            "task_index": 0,
            "node_pointer": identity.node_pointer,
            "task_ordinal": identity.ordinal,
            "branch": "continue",
            "next_position": next_position,
        },
    )


def _fixture(
    tmp_path: Path,
    *,
    include_post_variables: bool = True,
    include_post_control: bool = True,
    include_post_evidence: bool = False,
    include_agent_invocation: bool = False,
) -> tuple[Any, list[NodeInvocationIdentity]]:
    run = _strict_run(tmp_path)
    first = _invocation(run)
    second = replace(first, invocation_id="second", ordinal=2)
    third = replace(first, invocation_id="third", ordinal=3)
    store = ExecutionCheckpointStore.initialize_new_database(run.run_directory, _ped_binding(run))
    store.append_pre(first, input_origin="EXECUTED")
    first_next = {
        "scope_node_pointer": "/do",
        "task_index": 0,
        "node_pointer": first.node_pointer,
        "scope_terminal": False,
    }
    terminal = {
        "scope_node_pointer": "/do",
        "task_index": None,
        "node_pointer": None,
        "scope_terminal": True,
    }
    first_post: dict[str, Any] = {
        "effective_output": None,
        "output_origin": "EXECUTED",
    }
    second_post: dict[str, Any] = {
        "effective_output": {"from": "second"},
        "output_origin": "EXECUTED",
    }
    if include_post_variables:
        first_post["variables"] = {}
        second_post["variables"] = {}
    if include_post_control:
        first_post.update(next_position=first_next, control=_control(first, first_next))
        second_post.update(next_position=terminal, control=_control(second, terminal))
    if include_post_evidence:
        first_post["evidence_refs"] = _agent_evidence(
            first.invocation_id if include_agent_invocation else None
        )
    store.append_post(first, **first_post)
    store.append_pre(second, effective_input="recorded", input_origin="EXECUTED")
    store.append_post(second, **second_post)
    store.append_pre(third, effective_input={"from": "second"}, input_origin="EXECUTED")
    return run, [first, second, third]


def test_call_paths_separate_resume_and_inherited_inputs() -> None:
    planner = object.__new__(WorkflowExecutionPlanner)
    call_a = [{"node_pointer": "/do/0/child", "iteration_vector": [0]}]
    call_b = [{"node_pointer": "/do/0/child", "iteration_vector": [1]}]
    paths = {
        "parent-a": {"calls": call_a},
        "parent-b": {"calls": call_b},
        "child-a-next": {"calls": call_a},
    }
    planner._pins = SimpleNamespace(address=lambda source, _root: source)
    planner._inspector = SimpleNamespace(
        inspect_records=lambda _target, identity: (
            SimpleNamespace(pre=SimpleNamespace(source=paths[identity.execution_id])),
            None,
            None,
        )
    )
    summary = {
        "scope_terminal": False,
        "scope_node_pointer": "/do/1",
        "task_index": 0,
        "node_pointer": "/do/1/work",
    }
    planner._validate_next_position = lambda *_args: (True, summary, None)
    identity_args = {
        "definition_id": "definition",
        "definition_revision": 1,
        "iteration_vector": (0,),
        "ordinal": 1,
        "scope": "child[0]",
    }
    selected = NodeInvocationIdentity(
        execution_id="parent-a",
        node_pointer="/do/0/start",
        invocation_id="start-a",
        **identity_args,
    )
    wrong_child = NodeInvocationIdentity(
        execution_id="parent-b",
        node_pointer="/do/1/work",
        invocation_id="work-b",
        **identity_args,
    )
    right_child = NodeInvocationIdentity(
        execution_id="child-a-next",
        node_pointer="/do/1/work",
        invocation_id="work-a",
        **identity_args,
    )
    identities = [selected, wrong_child, right_child]
    selected_address = {"calls": call_a}

    indices, _position, issue = planner._select_indices(
        "resume",
        identities,
        0,
        SimpleNamespace(next_position=SimpleNamespace(present=True)),
        selected_address,
        None,
        SimpleNamespace(),
    )
    assert indices == [2]
    assert issue is None

    inherited = planner._input_resolution(
        None,
        None,
        SimpleNamespace(effective_input=SimpleNamespace(present=True, value="saved")),
        {},
        right_child,
        2,
        identities,
        {
            selected: {"action": "execute", "output": {"present": True, "value": "from-a"}},
            wrong_child: {
                "action": "execute",
                "output": {"present": True, "value": "from-b"},
            },
        },
        {},
        None,
        lambda candidate: (None, None, None),
        lambda candidate: (
            {"calls": paths[candidate.execution_id]["calls"]},
            {},
            None,
        ),
        lambda: None,
    )
    assert inherited["value"] == "from-a"


def _agent_evidence(invocation_id: str | None = None) -> tuple[EvidenceReference, ...]:
    result_identity: dict[str, Any] = {"dispatch_state": "ACCEPTED"}
    if invocation_id is not None:
        result_identity["invocation_id"] = invocation_id
    return (
        EvidenceReference("agent-request", {"id": "request-1"}, "a" * 64),
        EvidenceReference("agent-dispatch-receipt", {"dispatch_state": "ACCEPTED"}, "b" * 64),
        EvidenceReference("agent-result", result_identity, "c" * 64),
    )


def _complete_agent_post(run: Any, identity: NodeInvocationIdentity) -> None:
    terminal = {
        "scope_node_pointer": "/do",
        "task_index": None,
        "node_pointer": None,
        "scope_terminal": True,
    }
    store = ExecutionCheckpointStore.open_existing(run.run_directory, _ped_binding(run))
    store.append_post(
        identity,
        effective_output={"finished": True},
        variables={},
        output_origin="EXECUTED",
        next_position=terminal,
        control=_control(identity, terminal),
        evidence_refs=_agent_evidence(identity.invocation_id),
    )


def _stub_verified_recovery(
    monkeypatch: pytest.MonkeyPatch,
    run: Any,
    identity: NodeInvocationIdentity,
    *,
    status: str = "verified",
) -> None:
    store = ExecutionCheckpointStore.open_existing(run.run_directory, _ped_binding(run))
    post = store.get_checkpoint(identity, "POST")
    findings = tuple(
        SimpleNamespace(
            evidence_type=reference.evidence_type,
            status=status,
            execution_id=identity.execution_id,
            invocation_id=identity.invocation_id,
            node_pointer=identity.node_pointer,
            digest_sha256=reference.digest_sha256,
        )
        for reference in post.evidence_refs
    )
    saved_result = next(
        reference for reference in post.evidence_refs if reference.evidence_type == "agent-result"
    )
    findings += (
        SimpleNamespace(
            evidence_type="agent_saved_text",
            status=status,
            execution_id=identity.execution_id,
            invocation_id=identity.invocation_id,
            node_pointer=identity.node_pointer,
            digest_sha256=saved_result.digest_sha256,
        ),
    )
    analysis = SimpleNamespace(binding_status="verified", evidence=findings)

    def analyze(
        self: RecoveryAnalyzer,
        run_id: str,
        *,
        expected_workflow_id: str,
        expected_request_digest: str,
    ) -> Any:
        del self, run_id, expected_workflow_id, expected_request_digest
        return analysis

    monkeypatch.setattr(RecoveryAnalyzer, "analyze", analyze)


def _save_profile(run: Any, profile_id: str, changes: list[dict[str, Any]]) -> DebugProfileStore:
    store = DebugProfileStore(run.state_root, (str(run.workspace),))
    definition_id = run.manifest["definition_id"]
    for revision, change in enumerate(changes):
        store.save(
            definition_id,
            1,
            profile_id,
            revision,
            f"{profile_id}-{revision}",
            change,
        )
    return store


def _pin(identity: NodeInvocationIdentity, kind: str, value: Any) -> dict[str, Any]:
    return {"action": "pin", "address": _address(identity, kind), "value": value}


def _preview(
    run: Any,
    identity: NodeInvocationIdentity,
    *,
    mode: str,
    profile_id: str = "main",
    profile_revision: int = 1,
    explicit_inputs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload = {
        **_target(run),
        "profile_id": profile_id,
        "profile_revision": profile_revision,
        "mode": mode,
        "invocation": {
            **asdict(identity),
            "iteration_vector": list(identity.iteration_vector),
        },
        "explicit_inputs": explicit_inputs,
    }
    return WorkflowDebugService(run.state_root, (str(run.workspace),)).request("preview", payload)


def test_preview_modes_priority_null_inheritance_and_output_evidence(tmp_path: Path) -> None:
    run, identities = _fixture(tmp_path)
    first, second, third = identities
    _save_profile(
        run,
        "main",
        [
            _pin(first, "PRE", "first-input"),
            _pin(first, "POST", "first-output"),
            _pin(second, "PRE", None),
            _pin(third, "POST", "third-output"),
        ],
    )
    plain_store = _save_profile(run, "plain", [_pin(first, "PRE", "temporary")])
    first_key = next(iter(plain_store.get(run.manifest["definition_id"], "plain").data["pins"]))
    plain_store.save(
        run.manifest["definition_id"],
        1,
        "plain",
        1,
        "plain-remove",
        {"action": "remove", "key": first_key},
    )

    with_override = _preview(
        run,
        second,
        mode="single",
        profile_revision=4,
        explicit_inputs=[{"address": _address(second, "PRE"), "value": None}],
    )
    assert [row["identity"]["invocation_id"] for row in with_override["items"]] == ["second"]
    assert with_override["items"][0]["input"] == {
        "source": "explicit",
        "present": True,
        "value": None,
        "status": "planned",
    }
    assert with_override["items"][0]["action"] == "execute"

    pinned = _preview(run, second, mode="single", profile_revision=4)
    assert pinned["items"][0]["input"]["source"] == "PIN"
    assert pinned["items"][0]["input"]["present"] is True
    assert pinned["items"][0]["input"]["value"] is None
    assert pinned["items"][0]["action"] == "execute"

    to = _preview(run, second, mode="to", profile_revision=4)
    assert [row["identity"]["invocation_id"] for row in to["items"]] == [
        "first-invocation",
        "second",
    ]
    assert to["items"][0]["action"] == "skip_candidate"
    assert to["items"][0]["state_evidence"]["output_origin"] == "EXECUTED"
    assert to["items"][1]["identity"]["invocation_id"] == "second"

    inherited = _preview(run, second, mode="single", profile_id="plain", profile_revision=2)
    assert inherited["items"][0]["input"]["source"] == "inherited"
    assert inherited["items"][0]["input"]["present"] is True
    assert inherited["items"][0]["input"]["value"] is None

    absent = _preview(run, first, mode="single", profile_id="plain", profile_revision=2)
    assert absent["items"][0]["input"]["source"] == "evaluation"
    assert absent["items"][0]["input"]["present"] is False
    assert "value" not in absent["items"][0]["input"]

    from_plan = _preview(run, third, mode="from", profile_revision=4)
    assert [row["identity"]["invocation_id"] for row in from_plan["items"]] == ["third"]
    assert from_plan["items"][0]["input"]["source"] == "inherited"
    assert from_plan["items"][0]["input"]["value"] == {"from": "second"}
    assert from_plan["items"][0]["output"]["status"] == "unresolved"
    assert from_plan["items"][0]["reason"] == "post_checkpoint_missing"
    assert from_plan["items"][0]["output"]["present"] is True


def test_resume_starts_at_verified_post_next_position_and_missing_is_unresolved(
    tmp_path: Path,
) -> None:
    run, identities = _fixture(tmp_path)
    first, second, third = identities
    _save_profile(run, "main", [_pin(first, "PRE", "fixture")])

    resumed = _preview(run, first, mode="resume")
    assert resumed["resume_start"]["node_pointer"] == first.node_pointer
    assert [row["identity"]["invocation_id"] for row in resumed["items"]] == [
        "second",
        "third",
    ]

    missing = _preview(run, third, mode="resume")
    assert missing["items"] == []
    assert missing["unresolved"][0]["reason"] == "resume_post_missing"
    assert missing["unresolved"][0]["retryable"] is False


def test_changed_branch_input_marks_later_path_dynamic(tmp_path: Path) -> None:
    run, identities = _fixture(tmp_path)
    first, second, _ = identities
    _save_profile(
        run,
        "branch",
        [_pin(first, "PRE", "changed-input"), _pin(first, "POST", None)],
    )
    original_resolve = DebugPins.resolve_address

    def branch_resolve(
        self: DebugPins, root: Any, address: dict[str, Any]
    ) -> tuple[Any, dict[str, Any], str]:
        if address["ordinal"] == first.ordinal:
            return root, {"switch": [{"case": {"value": True}, "then": "first"}]}, "switch"
        return original_resolve(self, root, address)

    DebugPins.resolve_address = branch_resolve
    try:
        result = _preview(run, second, mode="to", profile_id="branch", profile_revision=2)
    finally:
        DebugPins.resolve_address = original_resolve

    assert result["dynamic"] is True
    assert result["items"][0]["control"]["status"] == "dynamic"
    assert result["items"][1]["reachability"] == "dynamic"
    assert result["dynamic_frontier"]["reason"] == "control_input_overridden"


def test_first_dynamic_frontier_is_kept_for_all_later_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, identities = _fixture(tmp_path)
    first, second, third = identities
    _save_profile(
        run,
        "frontier",
        [_pin(first, "PRE", "changed-first"), _pin(second, "PRE", "changed-second")],
    )
    original_resolve = DebugPins.resolve_address

    def branch_resolve(
        self: DebugPins, root: Any, address: dict[str, Any]
    ) -> tuple[Any, dict[str, Any], str]:
        if address["ordinal"] == first.ordinal:
            return root, {"switch": [{"case": {"value": True}, "then": "first"}]}, "test-signature"
        return original_resolve(self, root, address)

    monkeypatch.setattr(DebugPins, "resolve_address", branch_resolve)
    result = _preview(run, third, mode="to", profile_id="frontier", profile_revision=2)

    assert result["dynamic_frontier"]["position"] == 1
    assert [item["reachability"] for item in result["items"]] == [
        "observed",
        "dynamic",
        "dynamic",
    ]


@pytest.mark.parametrize(
    ("missing", "expected_reason"),
    [
        ("variables", "post_variables_missing"),
        ("control", "post_control_missing"),
        ("side_effect", "side_effect_evidence_missing"),
    ],
)
def test_output_pin_reports_each_missing_state_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
    expected_reason: str,
) -> None:
    run, identities = _fixture(
        tmp_path,
        include_post_variables=missing != "variables",
        include_post_control=missing != "control",
    )
    first = identities[0]
    _save_profile(run, "evidence", [_pin(first, "POST", "fixed-output")])
    if missing == "side_effect":
        original_resolve = DebugPins.resolve_address

        def side_effect_resolve(
            self: DebugPins, root: Any, address: dict[str, Any]
        ) -> tuple[Any, dict[str, Any], str]:
            if address["ordinal"] == first.ordinal:
                return (
                    root,
                    {"call": "codexbridge-agent", "with": {"operation": "invoke"}},
                    "test-signature",
                )
            return original_resolve(self, root, address)

        monkeypatch.setattr(DebugPins, "resolve_address", side_effect_resolve)

    result = _preview(run, first, mode="single", profile_id="evidence", profile_revision=1)
    item = result["items"][0]

    assert item["action"] == "unresolved"
    assert item["reason"] == expected_reason
    assert item["state_evidence"]["sufficient"] is False
    assert item["state_evidence"]["checks"][missing]["status"] == "missing"
    if missing == "side_effect":
        assert (
            item["state_evidence"]["checks"]["side_effect"]["verification"][
                "agent_saved_text_reparse"
            ]
            == "missing"
        )


def test_output_pin_rejects_mismatched_side_effect_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, identities = _fixture(tmp_path, include_post_evidence=True, include_agent_invocation=True)
    first = identities[0]
    _save_profile(run, "evidence-mismatch", [_pin(first, "POST", "fixed-output")])
    _stub_verified_recovery(monkeypatch, run, first, status="mismatch")
    original_resolve = DebugPins.resolve_address

    def side_effect_resolve(
        self: DebugPins, root: Any, address: dict[str, Any]
    ) -> tuple[Any, dict[str, Any], str]:
        if address["ordinal"] == first.ordinal:
            return (
                root,
                {"call": "codexbridge-agent", "with": {"operation": "invoke"}},
                "test-signature",
            )
        return original_resolve(self, root, address)

    monkeypatch.setattr(DebugPins, "resolve_address", side_effect_resolve)
    result = _preview(
        run,
        first,
        mode="single",
        profile_id="evidence-mismatch",
        profile_revision=1,
    )
    item = result["items"][0]

    assert item["action"] == "unresolved"
    assert item["reason"] == "side_effect_evidence_mismatch"
    assert item["state_evidence"]["checks"]["side_effect"]["status"] == "mismatch"
    assert (
        item["state_evidence"]["checks"]["side_effect"]["verification"]["agent_saved_text_reparse"]
        == "mismatch"
    )


def test_completed_side_effect_does_not_reuse_while_upstream_is_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, identities = _fixture(tmp_path)
    third = identities[2]
    _complete_agent_post(run, third)
    _stub_verified_recovery(monkeypatch, run, third)
    profile = _save_profile(run, "empty", [_pin(identities[0], "PRE", "temporary")])
    first_pin = next(iter(profile.get(run.manifest["definition_id"], "empty").data["pins"]))
    profile.save(
        run.manifest["definition_id"],
        1,
        "empty",
        1,
        "remove-temporary-pin",
        {"action": "remove", "key": first_pin},
    )
    original_resolve = DebugPins.resolve_address

    def side_effect_resolve(
        self: DebugPins, root: Any, address: dict[str, Any]
    ) -> tuple[Any, dict[str, Any], str]:
        if address["ordinal"] == third.ordinal:
            return (
                root,
                {"call": "codexbridge-agent", "with": {"operation": "invoke"}},
                "test-signature",
            )
        return original_resolve(self, root, address)

    monkeypatch.setattr(DebugPins, "resolve_address", side_effect_resolve)
    result = _preview(run, third, mode="to", profile_id="empty", profile_revision=2)
    item = result["items"][-1]

    assert item["input"]["source"] == "evaluation"
    assert item["input"]["reason"] == "upstream_node_planned"
    assert item["action"] == "unresolved"
    assert item["reason"] == "completed_side_effect_input_unresolved", str(
        item["state_evidence"]["checks"]["side_effect"]
    )


def test_changed_upstream_output_pin_blocks_completed_side_effect_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, identities = _fixture(tmp_path)
    second, third = identities[1], identities[2]
    _complete_agent_post(run, third)
    _stub_verified_recovery(monkeypatch, run, third)
    _save_profile(run, "upstream-output", [_pin(second, "POST", {"changed": True})])
    original_resolve = DebugPins.resolve_address

    def side_effect_resolve(
        self: DebugPins, root: Any, address: dict[str, Any]
    ) -> tuple[Any, dict[str, Any], str]:
        if address["ordinal"] == third.ordinal:
            return (
                root,
                {"call": "codexbridge-agent", "with": {"operation": "invoke"}},
                "test-signature",
            )
        return original_resolve(self, root, address)

    monkeypatch.setattr(DebugPins, "resolve_address", side_effect_resolve)
    result = _preview(
        run,
        third,
        mode="single",
        profile_id="upstream-output",
        profile_revision=1,
    )
    item = result["items"][0]

    assert item["input"]["source"] == "inherited"
    assert item["input"]["via"] == "OUTPUT_PIN"
    assert item["input"]["value"] == {"changed": True}
    assert item["action"] == "unresolved"
    assert item["reason"] == "completed_side_effect_input_changed"


def test_side_effect_without_post_is_unresolved_and_preview_does_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, identities = _fixture(tmp_path)
    first, _, third = identities
    store = _save_profile(run, "empty", [_pin(first, "PRE", "temporary")])
    saved = store.get(run.manifest["definition_id"], "empty")
    key = next(iter(saved.data["pins"]))
    store.save(
        run.manifest["definition_id"], 1, "empty", 1, "remove-pin", {"action": "remove", "key": key}
    )

    original_resolve = DebugPins.resolve_address

    def stateful_resolve(
        self: DebugPins, root: Any, address: dict[str, Any]
    ) -> tuple[Any, dict[str, Any], str]:
        if address["ordinal"] == third.ordinal:
            return root, {"call": "codexbridge-agent"}, "test-signature"
        return original_resolve(self, root, address)

    monkeypatch.setattr(DebugPins, "resolve_address", stateful_resolve)
    try:
        databases = sorted(run.state_root.rglob("*.sqlite"))
        before = {path: _logical_snapshot(path) for path in databases}
        result = _preview(run, third, mode="single", profile_id="empty", profile_revision=2)
        after = {path: _logical_snapshot(path) for path in databases}
        assert result["items"][0]["action"] == "unresolved"
        assert result["items"][0]["reason"] == "side_effect_state_unknown"
        assert before == after

        _complete_agent_post(run, third)
        _stub_verified_recovery(monkeypatch, run, third)
        before_reuse = {
            path: _logical_snapshot(path) for path in sorted(run.state_root.rglob("*.sqlite"))
        }
        reused = _preview(run, third, mode="single", profile_id="empty", profile_revision=2)
        after_reuse = {path: _logical_snapshot(path) for path in before_reuse}
        assert reused["items"][0]["action"] == "reuse"
        assert reused["items"][0]["output"] == {
            "source": "checkpoint",
            "present": True,
            "value": {"finished": True},
            "origin": "EXECUTED",
            "status": "reused",
        }
        assert (
            reused["items"][0]["state_evidence"]["checks"]["side_effect"]["verification"][
                "agent_saved_text_reparse"
            ]
            == "verified"
        )
        assert before_reuse == after_reuse

        changed_input = _preview(
            run,
            third,
            mode="single",
            profile_id="empty",
            profile_revision=2,
            explicit_inputs=[{"address": _address(third, "PRE"), "value": {"changed": True}}],
        )
    finally:
        DebugPins.resolve_address = original_resolve

    assert changed_input["items"][0]["input"]["status"] == "planned"
    assert changed_input["items"][0]["action"] == "unresolved"
    assert changed_input["items"][0]["reason"] == "completed_side_effect_input_changed"


def test_profile_revision_mismatch_is_reported_for_the_bound_run(tmp_path: Path) -> None:
    run, identities = _fixture(tmp_path)
    definition_id = run.manifest["definition_id"]
    definitions = StrictWorkflowDefinitionStore(run.state_root)
    current = definitions.get_d6_exact(definition_id, 1)
    definitions.update(
        definition_id=definition_id,
        expected_revision=1,
        mutation_request_id="preview-definition-revision-2",
        source_yaml=current.source_yaml + "\n# preview revision two\n",
        max_live_codex_jobs=1,
        contract=parse_strict_json(current.contract_json_canonical or "{}"),
    )
    assert definitions.get_d6_exact(definition_id, 2).revision == 2
    profile_store = DebugProfileStore(run.state_root, (str(run.workspace),))
    profile_store.save(
        definition_id,
        2,
        "newer",
        0,
        "newer-profile",
        _pin(identities[0], "PRE", "new-revision"),
    )

    result = _preview(
        run,
        identities[0],
        mode="single",
        profile_id="newer",
        profile_revision=1,
    )
    assert result == {"error": "debug_binding_mismatch"}
