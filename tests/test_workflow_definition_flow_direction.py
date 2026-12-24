from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx2 as httpx
import pytest

from codex_bridge.activity import ActivityStore
from codex_bridge.config import BridgeConfig
from codex_bridge.ui_api import create_ui_app
from codex_bridge.workflows.definition_flow_direction import (
    WorkflowDefinitionFlowDirectionStore,
)
from codex_bridge.workflows.definition_layouts import WorkflowDefinitionLayoutStore
from codex_bridge.workflows.definitions import (
    DefinitionFlowDirectionConflict,
    WorkflowDefinitionRepository,
)
from tests.test_workflow_definition_api import _TOKEN, _auth, _payload, _source, _transport


def test_flow_direction_store_defaults_without_read_creation_and_cas(tmp_path: Path) -> None:
    state_root = tmp_path / "flow-state"
    definition_id = "00000000-0000-4000-8000-000000000001"
    store = WorkflowDefinitionFlowDirectionStore(state_root)

    assert store.get(definition_id).flow_direction == "top_to_bottom"
    assert store.get(definition_id).version == 0
    assert not state_root.exists()

    saved = store.update(
        definition_id,
        flow_direction="left_to_right",
        expected_version=0,
    )
    assert (saved.flow_direction, saved.version) == ("left_to_right", 1)
    assert store.get(definition_id) == saved
    assert (
        store.update(
            definition_id,
            flow_direction="left_to_right",
            expected_version=1,
        )
        == saved
    )
    with pytest.raises(DefinitionFlowDirectionConflict):
        store.update(
            definition_id,
            flow_direction="right_to_left",
            expected_version=0,
        )

    internal = store.update(
        definition_id,
        flow_direction="bottom_to_top",
        expected_version=1,
    )
    assert (internal.flow_direction, internal.version) == ("bottom_to_top", 2)


@pytest.mark.asyncio
async def test_flow_direction_routes_are_definition_scoped_and_independent_from_layout_metadata(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)

    class FakeBridge:
        app_server_ready = True
        app_server_os_pid = 4567

    config = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),), environ={}, config_data={}
    )
    config = replace(config, ui_port=18001, control_token=_TOKEN)
    app = create_ui_app(FakeBridge(), ActivityStore(), config, workflow_definitions=repository)

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        created = await client.post(
            "/ui-api/control/workflow-definitions",
            headers=_auth(),
            json=_payload("flow-create-one", _source("flow-one")),
        )
        definition_id = created.json()["definition_id"]
        route = f"/ui-api/control/workflow-definitions/{definition_id}/flow-direction"
        original_metadata = repository.get_metadata(definition_id)
        original_layout_revision = WorkflowDefinitionLayoutStore(state_root).latest_revision_number(
            definition_id, 1
        )
        flow_store_path = state_root / "definition_flow_directions.sqlite"

        initial = await client.get(route, headers=_auth())
        read_did_not_create = not flow_store_path.exists()
        changed = await client.put(
            route,
            headers=_auth(),
            json={"expected_version": 0, "flow_direction": "right_to_left"},
        )
        stale = await client.put(
            route,
            headers=_auth(),
            json={"expected_version": 0, "flow_direction": "left_to_right"},
        )
        left_to_right = await client.put(
            route,
            headers=_auth(),
            json={"expected_version": 1, "flow_direction": "left_to_right"},
        )
        no_op = await client.put(
            route,
            headers=_auth(),
            json={"expected_version": 2, "flow_direction": "left_to_right"},
        )
        internal = await client.put(
            route,
            headers=_auth(),
            json={"expected_version": 2, "flow_direction": "bottom_to_top"},
        )
        missing = await client.get(
            "/ui-api/control/workflow-definitions/00000000-0000-4000-8000-000000000099/flow-direction",
            headers=_auth(),
        )

    assert initial.status_code == 200
    assert initial.json() == {
        "definition_id": definition_id,
        "flow_direction": "top_to_bottom",
        "version": 0,
        "updated_at": None,
    }
    assert read_did_not_create
    assert changed.status_code == 200
    assert changed.json()["flow_direction"] == "right_to_left"
    assert changed.json()["version"] == 1
    assert left_to_right.status_code == 200
    assert left_to_right.json()["flow_direction"] == "left_to_right"
    assert left_to_right.json()["version"] == 2
    assert no_op.status_code == 200
    assert no_op.json()["version"] == 2
    assert stale.status_code == 409
    assert stale.json() == {"error": "flow_direction_conflict"}
    assert internal.status_code == 400
    assert missing.status_code == 404
    assert repository.get_metadata(definition_id) == original_metadata
    assert (
        WorkflowDefinitionLayoutStore(state_root).latest_revision_number(definition_id, 1)
        == original_layout_revision
    )


@pytest.mark.asyncio
async def test_flow_direction_routes_require_existing_control_auth_and_strict_payload(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "workflow-state"
    repository = WorkflowDefinitionRepository(state_root)

    class FakeBridge:
        app_server_ready = True
        app_server_os_pid = 4567

    config = BridgeConfig.from_sources(
        explicit_allowed_roots=(str(tmp_path),), environ={}, config_data={}
    )
    config = replace(config, ui_port=18001, control_token=_TOKEN)
    app = create_ui_app(FakeBridge(), ActivityStore(), config, workflow_definitions=repository)
    saved = repository.create(
        mutation_request_id="flow-route-create",
        source_yaml=_source("flow-route"),
        max_live_codex_jobs=1,
    )
    route = f"/ui-api/control/workflow-definitions/{saved.definition_id}/flow-direction"

    async with httpx.AsyncClient(transport=_transport(app), base_url="http://localhost") as client:
        unauthorized = await client.get(route)
        extra_field = await client.put(
            route,
            headers=_auth(),
            json={
                "expected_version": 0,
                "flow_direction": "left_to_right",
                "layout_revision": 0,
            },
        )
        bool_version = await client.put(
            route,
            headers=_auth(),
            json={"expected_version": True, "flow_direction": "left_to_right"},
        )

    assert unauthorized.status_code == 403
    assert extra_field.status_code == 400
    assert bool_version.status_code == 400
