from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from codex_bridge.workflows import debug_profiles
from codex_bridge.workflows.contracts import ContractError, parse_strict_json
from codex_bridge.workflows.debug_pins import InvalidPin, source_json
from codex_bridge.workflows.debug_profiles import DebugProfileStore, ProfileConflict, ProfileMissing
from codex_bridge.workflows.execution_checkpoints import (
    ExecutionCheckpointBindingMismatch,
    ExecutionCheckpointStore,
)
from codex_bridge.workflows.strict_definitions import StrictWorkflowDefinitionStore
from tests.test_workflow_data_inspector import _invocation, _reader
from tests.test_workflow_recovery_analyzer import _logical_snapshot, _ped_binding, _strict_run


def _pin(value: object = False) -> dict:
    return {
        "action": "pin",
        "address": {
            "calls": [],
            "node_pointer": "/do/0/first",
            "iteration_vector": [],
            "scope": "workflow",
            "ordinal": 1,
            "kind": "POST",
        },
        "value": value,
    }


def _legacy_profile(
    store: DebugProfileStore,
    definition_id: str,
    monkeypatch: pytest.MonkeyPatch,
    *changes: dict,
) -> None:
    # Seed immutable revisions through the old save contract.
    with monkeypatch.context() as patch:
        patch.setattr(debug_profiles, "MAX_MCP_RESPONSE_BYTES", float("inf"))
        for index, change in enumerate(changes):
            store.save(definition_id, 1, "main", index, f"legacy-{index}", change)


def test_import_edit_replay_and_unpin_survive_reopen(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    reader, target = _reader(run)
    node = _invocation(run)
    ped = ExecutionCheckpointStore.initialize_new_database(run.run_directory, _ped_binding(run))
    ped.append_pre(node, effective_input=None, input_origin="REUSED")
    ped.append_post(node, effective_output="private fixture", output_origin="EXECUTED")
    before = {p: _logical_snapshot(p) for p in run.state_root.rglob("*.sqlite")}
    store = DebugProfileStore(run.state_root, (str(run.workspace),))
    assert store.history(node.definition_id) == []
    with pytest.raises(ProfileMissing):
        store.get(node.definition_id, "sample")
    assert not (run.state_root / "debug_profiles.sqlite").exists()
    data = reader.inspect(target, node)
    assert data.post is not None
    source = source_json(data.pre.source)
    args = (node.definition_id, 1, "sample")
    first = store.save(*args, 0, "import1", {"action": "import", "source": source})
    second = store.save(
        *args, 1, "import2", {"action": "import", "source": source_json(data.post.source)}
    )
    assert "private fixture" not in repr(second)
    assert store.save(*args, 0, "import1", {"action": "import", "source": source}) == first
    assert len(second.data["pins"]) == 2
    key, pin = next(iter(first.data["pins"].items()))
    assert pin["value"] is None
    assert pin["source_origin"] == "REUSED"
    assert pin["source"] == source
    with pytest.raises(ExecutionCheckpointBindingMismatch):
        store.save(
            *args,
            2,
            "bad",
            {"action": "import", "source": {**source, "checkpoint_sha256": "a" * 64}},
        )
    edited = store.save(*args, 2, "edit", {"action": "edit", "key": key, "value": 0})
    assert edited.data["pins"][key]["source"] == source
    assert edited.data["pins"][key]["origin"] == "EDITED"
    assert edited.data["pins"][key]["value"] == 0
    final = store.save(*args, 3, "remove", {"action": "remove", "key": key})
    assert key not in final.data["pins"]
    reopened = DebugProfileStore(run.state_root, ())
    assert reopened.get(node.definition_id, "sample") == final
    assert reopened.get(node.definition_id, "sample", 1) == first
    assert [r["revision"] for r in reopened.history(node.definition_id, limit=2, offset=1)] == [
        3,
        2,
    ]
    assert before == {p: _logical_snapshot(p) for p in before}
    with sqlite3.connect(run.state_root / "debug_profiles.sqlite") as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE profiles SET body='{}'")


def test_profile_compare_and_swap_schema_and_strict_values(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    store = DebugProfileStore(run.state_root, (str(run.workspace),))
    args = (_invocation(run).definition_id, 1, "profile")
    change = dict(_pin(), value_schema={"type": "boolean"})
    first = store.save(*args, 0, "first", change)
    key = next(iter(first.data["pins"]))
    assert first.data["pins"][key]["validation"] == "schema"
    assert first.data["pins"][key]["value"] is False
    with pytest.raises(ProfileConflict):
        store.save(*args, 0, "first", _pin(True))
    with pytest.raises(ProfileConflict):
        store.save(*args, 0, "stale", _pin())
    for value in [1, None, float("inf")]:
        with pytest.raises(ContractError):
            store.save(*args, 1, "invalid", {"action": "edit", "key": key, "value": value})
    with pytest.raises(InvalidPin):
        store.save(
            *args,
            1,
            "bad",
            {**_pin(), "address": {**change["address"], "node_pointer": "/do/0/not-present"}},
        )
    assert store.get(args[0], "profile") == first


def test_migration_only_carries_compatible_values_to_a_new_revision(tmp_path: Path) -> None:
    run = _strict_run(tmp_path)
    store = DebugProfileStore(run.state_root, (str(run.workspace),))
    definitions = StrictWorkflowDefinitionStore(run.state_root)
    definition_id = _invocation(run).definition_id
    original = definitions.get_d6_exact(definition_id, 1)
    store.save(definition_id, 1, "case", 0, "first", _pin(""))
    for index, source in enumerate(
        (
            original.source_yaml + "\n# comment\n",
            original.source_yaml.replace("ok: true", "ok: false"),
        ),
        start=1,
    ):
        definitions.update(
            definition_id=definition_id,
            expected_revision=index,
            mutation_request_id=f"debug-test-revision-{index:04d}",
            source_yaml=source,
            max_live_codex_jobs=1,
            contract=parse_strict_json(original.contract_json_canonical),
        )
    with pytest.raises(InvalidPin):
        store.save(definition_id, 2, "case", 1, "edit", _pin())
    moved = store.save(definition_id, 2, "case", 1, "move", {"action": "migrate"})
    assert moved.data["definition_revision"] == 2
    with pytest.raises(InvalidPin):
        store.save(definition_id, 3, "case", 2, "changed", {"action": "migrate"})
    assert store.get(definition_id, "case") == moved
