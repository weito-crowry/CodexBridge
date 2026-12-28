from __future__ import annotations

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from codex_bridge.workflows.contracts import parse_strict_json
from codex_bridge.workflows.debug_api import WorkflowDebugService
from codex_bridge.workflows.debug_pins import DebugPins
from codex_bridge.workflows.debug_profiles import DebugProfileStore
from codex_bridge.workflows.execution_checkpoints import (
    ExecutionCheckpointStore,
    NodeInvocationIdentity,
    VersionedControlPayload,
)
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


def _fixture(tmp_path: Path) -> tuple[Any, list[NodeInvocationIdentity]]:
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
    store.append_post(
        first,
        effective_output=None,
        output_origin="EXECUTED",
        next_position=first_next,
        control=_control(first, first_next),
    )
    store.append_pre(second, effective_input="recorded", input_origin="EXECUTED")
    terminal = {
        "scope_node_pointer": "/do",
        "task_index": None,
        "node_pointer": None,
        "scope_terminal": True,
    }
    store.append_post(
        second,
        effective_output={"from": "second"},
        output_origin="EXECUTED",
        next_position=terminal,
        control=_control(second, terminal),
    )
    store.append_pre(third, input_origin="EXECUTED")
    return run, [first, second, third]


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


def test_side_effect_without_post_is_unresolved_and_preview_does_not_write(tmp_path: Path) -> None:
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

    DebugPins.resolve_address = stateful_resolve
    try:
        databases = sorted(run.state_root.rglob("*.sqlite"))
        before = {path: _logical_snapshot(path) for path in databases}
        result = _preview(run, third, mode="single", profile_id="empty", profile_revision=2)
        after = {path: _logical_snapshot(path) for path in databases}
        assert result["items"][0]["action"] == "unresolved"
        assert result["items"][0]["reason"] == "side_effect_state_unknown"
        assert before == after

        ped = ExecutionCheckpointStore.open_existing(run.run_directory, _ped_binding(run))
        terminal = {
            "scope_node_pointer": "/do",
            "task_index": None,
            "node_pointer": None,
            "scope_terminal": True,
        }
        ped.append_post(
            third,
            effective_output={"finished": True},
            output_origin="EXECUTED",
            next_position=terminal,
            control=_control(third, terminal),
        )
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
