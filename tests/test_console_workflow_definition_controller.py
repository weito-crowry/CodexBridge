from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2 as httpx
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget
from starlette.applications import Starlette

from codex_bridge.console.i18n import tr
from codex_bridge.console.workflow_definition_session import DefinitionEditingSession
from codex_bridge.console.workflow_definitions_dialog import (
    WorkflowDefinitionEditorWidget,
    WorkflowDefinitionListWidget,
)
from codex_bridge.console.workflow_definitions_v1_adapter import (
    WorkflowDefinitionsV1Adapter,
    WorkflowDefinitionsV2Adapter,
)
from codex_bridge.workflows.definition_api import create_workflow_definition_routes
from codex_bridge.workflows.definitions import WorkflowDefinitionRepository
from codex_bridge.workflows.layout_types import WorkflowEdgeSelection


class Signal:
    def __init__(self) -> None:
        self._slots: list[Any] = []

    def connect(self, slot: Any) -> None:
        self._slots.append(slot)

    def disconnect(self, slot: Any) -> None:
        self._slots.remove(slot)

    def emit(self, *args: Any) -> None:
        for slot in tuple(self._slots):
            slot(*args)


class FakeDefinitionClient:
    def __init__(self) -> None:
        self.workflow_succeeded = Signal()
        self.workflow_failed = Signal()
        self.calls: list[tuple[str, str, str, object]] = []
        self.aborted: list[str] = []

    def get_control_workflow_definitions(
        self, token: str, *, key: str, cursor: str | None, limit: int
    ) -> bool:
        self.calls.append(("list", key, token, {"cursor": cursor, "limit": limit}))
        return True

    def get_control_workflow_definition(
        self, definition_id: str, token: str, *, key: str, revision: int | None = None
    ) -> bool:
        self.calls.append(("detail", key, token, (definition_id, revision)))
        return True

    def get_control_workflow_definition_layout(
        self, definition_id: str, revision: int, token: str, *, key: str
    ) -> bool:
        self.calls.append(("layout", key, token, (definition_id, revision)))
        return True

    def put_control_workflow_definition_layout(
        self,
        definition_id: str,
        revision: int,
        token: str,
        *,
        expected_layout_revision: int,
        layout: object,
        key: str,
    ) -> bool:
        self.calls.append(
            (
                "layout_save",
                key,
                token,
                (definition_id, revision, expected_layout_revision, layout),
            )
        )
        return True

    def get_control_workflow_definition_flow_direction(
        self, definition_id: str, token: str, *, key: str
    ) -> bool:
        self.calls.append(("flow_direction", key, token, definition_id))
        return True

    def put_control_workflow_definition_flow_direction(
        self,
        definition_id: str,
        token: str,
        *,
        expected_version: int,
        flow_direction: str,
        key: str,
    ) -> bool:
        self.calls.append(
            ("flow_direction_save", key, token, (definition_id, expected_version, flow_direction))
        )
        return True

    def validate_control_workflow_definition(
        self, token: str, payload: object, *, key: str
    ) -> bool:
        self.calls.append(("validate", key, token, payload))
        return True

    def create_control_workflow_definition(self, token: str, payload: object, *, key: str) -> bool:
        self.calls.append(("create", key, token, payload))
        return True

    def update_control_workflow_definition(
        self,
        definition_id: str,
        token: str,
        payload: object,
        *,
        etag: str,
        key: str,
    ) -> bool:
        self.calls.append(("update", key, token, (definition_id, payload, etag)))
        return True

    def post_control_saved_workflow(
        self, definition_id: str, token: str, payload: object, *, key: str
    ) -> bool:
        self.calls.append(("saved_start", key, token, (definition_id, payload)))
        return True

    def abort_workflow_request(self, key: str) -> None:
        self.aborted.append(key)

    def succeed(self, call: tuple[str, str, str, object], status: int, payload: object) -> None:
        self.workflow_succeeded.emit(call[1], status, payload)

    def fail(self, call: tuple[str, str, str, object], status: int, code: str) -> None:
        self.workflow_failed.emit(call[1], status, code)


class FakeWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._control_token: str | None = "token-one"
        self._ready = True

    def _can_display_control_token(self) -> bool:
        return self._ready and bool(self._control_token)


def test_v2_flow_direction_async_identity_save_and_conflict_refresh() -> None:
    _app()
    parent = FakeWindow()
    client = FakeDefinitionClient()
    definition_id = "00000000-0000-4000-8000-000000000021"
    editor = WorkflowDefinitionEditorWidget(
        session=DefinitionEditingSession(),
        definition_list_widget=WorkflowDefinitionListWidget(),
        default_tab="graph",
        presentation_mode="v2",
    )
    adapter = WorkflowDefinitionsV2Adapter(
        parent,
        client,
        (),
        lambda: (True, "token-one"),
        editor,
        editor._definition_list_widget,
    )
    adapter._view_active = True
    adapter.controller._selected_definition_id = definition_id
    payload = {
        "definition_id": definition_id,
        "revision": 1,
        "etag": '"workflow-definition-v2-' + "a" * 64 + '"',
        "source_yaml": "document:\n  name: graph\ndo:\n  - first: {set: {value: 1}}\n",
        "max_live_codex_jobs": 1,
        "document_name": "Graph",
    }
    assert editor.load_revision(
        payload,
        definition_id=definition_id,
        latest_revision=1,
        selected_revision=1,
    )
    editor.set_metadata_state(
        definition_id=definition_id,
        project_id=None,
        title="Graph",
        version=0,
    )
    editor.show()
    QApplication.processEvents()
    editor._refresh_graph_if_visible()
    adapter._begin_flow_direction_selection(definition_id)
    first_get = next(call for call in reversed(client.calls) if call[0] == "flow_direction")
    client.succeed(
        first_get,
        200,
        {
            "definition_id": definition_id,
            "flow_direction": "left_to_right",
            "version": 1,
            "updated_at": "2026-12-25T00:00:00Z",
        },
    )
    graph = editor.graph_widget
    assert graph.flow_direction == "left_to_right"
    assert graph.flow_direction_combo is not None
    graph.set_layout_editing_enabled(True)

    other_id = "00000000-0000-4000-8000-000000000022"
    adapter.controller._selected_definition_id = other_id
    adapter._begin_flow_direction_selection(other_id)
    stale_get = next(call for call in reversed(client.calls) if call[0] == "flow_direction")
    adapter.controller._selected_definition_id = definition_id
    adapter._begin_flow_direction_selection(definition_id)
    current_get = next(call for call in reversed(client.calls) if call[0] == "flow_direction")
    client.succeed(
        stale_get,
        200,
        {
            "definition_id": other_id,
            "flow_direction": "right_to_left",
            "version": 20,
            "updated_at": "2026-12-25T00:00:00Z",
        },
    )
    assert graph.flow_direction == "left_to_right"
    client.succeed(
        current_get,
        200,
        {
            "definition_id": definition_id,
            "flow_direction": "left_to_right",
            "version": 1,
            "updated_at": "2026-12-25T00:00:00Z",
        },
    )

    graph.flow_direction_combo.setCurrentIndex(graph.flow_direction_combo.findData("right_to_left"))
    assert graph.flow_direction_combo.isEnabled()
    assert graph.flow_direction_save_button.isEnabled(), (
        graph.flow_direction_combo.currentData(),
        graph.flow_direction,
        graph._flow_direction_version,
        graph._flow_direction_saving,
    )
    graph.flow_direction_save_button.click()
    saved = next(call for call in reversed(client.calls) if call[0] == "flow_direction_save")
    assert saved[3] == (definition_id, 1, "right_to_left")
    client.succeed(
        saved,
        200,
        {
            "definition_id": definition_id,
            "flow_direction": "right_to_left",
            "version": 2,
            "updated_at": "2026-12-25T00:00:01Z",
        },
    )
    assert graph.flow_direction == "right_to_left"

    graph.flow_direction_combo.setCurrentIndex(graph.flow_direction_combo.findData("left_to_right"))
    graph.flow_direction_save_button.click()
    conflicted = next(call for call in reversed(client.calls) if call[0] == "flow_direction_save")
    client.fail(conflicted, 409, "flow_direction_conflict")
    refreshed = next(call for call in reversed(client.calls) if call[0] == "flow_direction")
    assert graph.flow_direction_combo.currentData() == "right_to_left"
    client.succeed(
        refreshed,
        200,
        {
            "definition_id": definition_id,
            "flow_direction": "top_to_bottom",
            "version": 3,
            "updated_at": "2026-12-25T00:00:02Z",
        },
    )
    assert graph.flow_direction == "top_to_bottom"

    editor.set_latest_revision(2)
    calls_before_read_only_save = len(client.calls)
    adapter._save_flow_direction("left_to_right", 3)
    assert len(client.calls) == calls_before_read_only_save
    adapter.shutdown()
    editor.close()


def test_dirty_saved_definition_disables_flow_direction_save_in_ui() -> None:
    _app()
    parent = FakeWindow()
    client = FakeDefinitionClient()
    definition_id = "00000000-0000-4000-8000-000000000069"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    editor = WorkflowDefinitionEditorWidget(
        session=DefinitionEditingSession(),
        definition_list_widget=WorkflowDefinitionListWidget(),
        default_tab="graph",
        presentation_mode="v2",
    )
    adapter = WorkflowDefinitionsV2Adapter(
        parent,
        client,
        (),
        lambda: (True, "token-one"),
        editor,
        editor._definition_list_widget,
    )
    adapter._view_active = True
    adapter.controller._selected_definition_id = definition_id
    assert editor.load_revision(
        {
            "definition_id": definition_id,
            "revision": 1,
            "etag": '"workflow-definition-v2-' + "a" * 64 + '"',
            "source_yaml": source,
            "max_live_codex_jobs": 1,
            "document_name": "Graph",
        },
        definition_id=definition_id,
        latest_revision=1,
        selected_revision=1,
    )
    editor.set_metadata_state(
        definition_id=definition_id,
        project_id=None,
        title="Graph",
        version=0,
    )
    editor.show()
    QApplication.processEvents()
    editor._refresh_graph_if_visible()
    adapter._begin_flow_direction_selection(definition_id)
    direction_get = next(call for call in reversed(client.calls) if call[0] == "flow_direction")
    client.succeed(
        direction_get,
        200,
        {
            "definition_id": definition_id,
            "flow_direction": "top_to_bottom",
            "version": 0,
            "updated_at": None,
        },
    )

    widget = editor.graph_widget
    assert widget.flow_direction_combo is not None
    assert widget.flow_direction_save_button is not None
    assert widget.layout_source_eligible
    assert not widget.saved_layout_loaded
    widget.set_layout_editing_enabled(True)
    widget.flow_direction_combo.setCurrentIndex(
        widget.flow_direction_combo.findData("right_to_left")
    )
    assert widget.flow_direction_save_button.isEnabled()

    editor.yaml_editor.appendPlainText("# uncommitted source")
    assert not widget.layout_source_eligible
    assert not widget.flow_direction_combo.isEnabled()
    assert not widget.flow_direction_save_button.isEnabled()
    before = len([call for call in client.calls if call[0] == "flow_direction_save"])
    widget.flow_direction_save_button.click()
    assert len([call for call in client.calls if call[0] == "flow_direction_save"]) == before
    adapter.shutdown()
    editor.close()


def _app() -> QApplication:
    app = QApplication.instance()
    return app if app is not None else QApplication([])


def _click_layout_item(
    widget: Any,
    display_id: str,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    app = _app()
    item = widget._visible_items[display_id]
    view = widget.graph_view
    view.centerOn(item.sceneBoundingRect().center())
    app.processEvents()
    position = view.mapFromScene(item.sceneBoundingRect().center())
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, modifiers, pos=position)
    app.processEvents()


def _drag_layout_item(
    widget: Any,
    display_id: str,
    delta: QPointF,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    app = _app()
    item = widget._visible_items[display_id]
    view = widget.graph_view
    view.centerOn(item.sceneBoundingRect().center())
    app.processEvents()
    start = view.mapFromScene(item.sceneBoundingRect().center())
    end = view.mapFromScene(item.sceneBoundingRect().center() + delta)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, modifiers, pos=start)
    move_event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(end),
        QPointF(view.viewport().mapToGlobal(end)),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        modifiers,
    )
    app.sendEvent(view.viewport(), move_event)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, modifiers, pos=end)
    app.processEvents()


def _assert_scope_marker_labels_follow(widget: Any, display_ids: tuple[str, ...]) -> None:
    for display_id in display_ids:
        marker = widget._visible_items[display_id]
        label = next(
            item for item in widget._scene_text_items if item.data(0) == f"{display_id}:label"
        )
        assert label.pos() == QPointF(marker.x() + 20.0, marker.y() + 1.0)


def _assert_point_near(actual: QPointF, expected: QPointF) -> None:
    assert abs(actual.x() - expected.x()) <= 0.5
    assert abs(actual.y() - expected.y()) <= 0.5


def _summary(definition_id: str, revision: int = 2) -> dict[str, object]:
    return {
        "definition_id": definition_id,
        "latest_revision": revision,
        "document_name": "Recipe",
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
        "max_live_codex_jobs": 2,
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": "2026-12-02T00:00:00+00:00",
        "etag": '"workflow-definition-v2-' + "c" * 64 + '"',
    }


def _detail(
    definition_id: str,
    revision: int,
    source: str = "document:\n  name: Recipe\n",
    *,
    contract: dict[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "definition_id": definition_id,
        "revision": revision,
        "etag": '"workflow-definition-v2-' + "d" * 64 + '"',
        "source_yaml": source,
        "max_live_codex_jobs": 2,
        "document_name": "Recipe",
        "created_at": "2026-12-01T00:00:00+00:00",
        "source_sha256": "a" * 64,
        "canonical_sha256": "b" * 64,
    }
    if contract is not None:
        payload["contract"] = contract
        payload["contract_version"] = 2
        payload["contract_sha256"] = "c" * 64
        payload["binding_digest"] = "d" * 64
    return payload


def _layout(
    definition_id: str,
    definition_revision: int,
    scopes: dict[str, object] | None = None,
    *,
    layout_revision: int = 0,
) -> dict[str, object]:
    return {
        "definition_id": definition_id,
        "definition_revision": definition_revision,
        "layout_revision": layout_revision,
        "created_at": None,
        "schema_version": 1,
        "layout": {"schema_version": 1, "scopes": {} if scopes is None else scopes},
    }


def _layout_snapshot_response(
    definition_id: str,
    definition_revision: int,
    layout_revision: int,
    snapshot: dict[str, object],
) -> dict[str, object]:
    schema_version = snapshot.get("schema_version")
    return {
        "definition_id": definition_id,
        "definition_revision": definition_revision,
        "layout_revision": layout_revision,
        "created_at": None,
        "schema_version": schema_version,
        "layout": snapshot,
    }


def _controller() -> tuple[FakeWindow, FakeDefinitionClient, WorkflowDefinitionsV1Adapter]:
    _app()
    window = FakeWindow()
    client = FakeDefinitionClient()
    controller = WorkflowDefinitionsV1Adapter(
        window,
        client,
        (),
        lambda: (
            window._can_display_control_token(),
            window._control_token if window._ready else None,
        ),
    )
    controller.open()
    return window, client, controller


@pytest.fixture
def managed_controller() -> Iterator[Any]:
    controllers: list[WorkflowDefinitionsV1Adapter] = []

    def create() -> tuple[FakeWindow, FakeDefinitionClient, WorkflowDefinitionsV1Adapter]:
        result = _controller()
        controllers.append(result[2])
        return result

    yield create
    for controller in reversed(controllers):
        controller.shutdown()


def _load_one_definition(
    client: FakeDefinitionClient,
    controller: WorkflowDefinitionsV1Adapter,
    *,
    definition_id: str,
    revision: int = 2,
    source: str = "document:\n  name: Recipe\n",
) -> None:
    list_call = client.calls[-1]
    assert list_call[0] == "list"
    client.succeed(
        list_call, 200, {"definitions": [_summary(definition_id, revision)], "next_cursor": None}
    )
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    client.succeed(detail_call, 200, _detail(definition_id, revision, source))
    assert controller.dialog.current_definition_id == definition_id
    layout_call = client.calls[-1]
    assert layout_call[0] == "layout"
    client.succeed(layout_call, 200, _layout(definition_id, revision))


def test_controller_reads_and_applies_layout_for_exact_loaded_revision(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000014"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(definition_id, 3)], "next_cursor": None},
    )
    client.succeed(client.calls[-1], 200, _detail(definition_id, 3, source))

    layout_call = client.calls[-1]
    assert layout_call[0] == "layout"
    assert layout_call[3] == (definition_id, 3)
    client.succeed(
        layout_call,
        200,
        _layout(
            definition_id,
            3,
            {"/do": {"/do/0/first": {"x": -120, "y": 280, "shape": "ellipse"}}},
            layout_revision=4,
        ),
    )

    widget = controller.dialog.graph_widget
    assert widget._saved_layout_definition_id == definition_id
    assert widget._saved_layout_definition_revision == 3
    assert widget.saved_layout_loaded
    assert widget.saved_layout_revision == 4
    assert widget.node_items["/do/0/first"].pos().x() == -120
    assert widget.node_items["/do/0/first"].pos().y() == 280
    assert widget.node_items["/do/0/first"]._shape == "ellipse"


def test_controller_saves_full_layout_snapshot_with_exact_cas_and_commits_preview(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000051"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1, source=source)
    widget = adapter.dialog.graph_widget
    pointer = "/do/0/first"
    widget.set_layout_editing_enabled(True)
    assert widget.layout_source_eligible
    assert widget.saved_layout_loaded and widget.saved_layout_revision == 0
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    preview_position = widget.node_items[pointer].pos() + QPointF(160, 80)
    assert widget._apply_layout_preview_positions({pointer: preview_position})
    widget._finish_layout_preview(before)
    port_id = "c1111111-1111-4111-8111-111111111111"
    widget._layout_preview_custom_ports_by_scope = {
        "/do": {pointer: {port_id: {"u": 0.25, "v": 0.75}}}
    }
    assert widget.layout_preview_dirty

    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    saved_definition_id, saved_definition_revision, expected, snapshot = save_call[3]
    assert (saved_definition_id, saved_definition_revision, expected) == (definition_id, 1, 0)
    saved_scope = snapshot["scopes"]["/do"]
    assert saved_scope[pointer] == {"x": preview_position.x(), "y": preview_position.y()}
    assert snapshot["schema_version"] == 2
    assert snapshot["custom_ports_by_scope"] == {
        "/do": {pointer: {port_id: {"u": 0.25, "v": 0.75}}}
    }
    for display_id in ("@scope:/do:entry", "@scope:/do:exit"):
        endpoint_position = widget._visible_items[display_id].pos()
        assert saved_scope[display_id] == {
            "x": endpoint_position.x(),
            "y": endpoint_position.y(),
        }
    assert set(saved_scope) == {pointer, "@scope:/do:entry", "@scope:/do:exit"}
    assert snapshot["edge_endpoint_overrides_by_scope"] == {}
    assert widget.layout_editing_enabled
    assert widget._layout_save_in_flight
    assert not widget._layout_preview_editable()

    client.succeed(save_call, 200, _layout_snapshot_response(definition_id, 1, 1, snapshot))

    assert widget.saved_layout_revision == 1
    assert not widget.layout_preview_dirty
    assert not widget._layout_undo_stack and not widget._layout_redo_stack
    assert widget._selected_pointer == pointer
    assert widget.node_items[pointer].pos() == preview_position
    assert widget._saved_layout_snapshot() == snapshot
    assert not widget._layout_save_in_flight

    adapter.controller.refresh_layout()
    refresh_call = client.calls[-1]
    assert refresh_call[0] == "layout"
    client.succeed(refresh_call, 200, _layout_snapshot_response(definition_id, 1, 1, snapshot))
    assert widget.saved_layout_revision == 1
    assert widget._saved_layout_snapshot() == snapshot
    assert not widget.layout_preview_dirty


def test_controller_accepts_real_v2_layout_api_response_for_save_and_refresh(
    tmp_path: Path, managed_controller: Any
) -> None:
    token = "layout-controller-api-test-token"
    source = (
        "document:\n"
        '  dsl: "1.0.3"\n'
        "  namespace: codexbridge\n"
        "  name: graph\n"
        '  version: "1.0.0"\n'
        "evaluate:\n"
        "  language: jq\n"
        "  mode: strict\n"
        "do:\n"
        "  - alpha:\n"
        "      metadata:\n"
        '        display_name: "Alpha"\n'
        "      set:\n"
        "        ready: false\n"
        "  - beta:\n"
        "      metadata:\n"
        '        display_name: "Beta"\n'
        "      call: codex-job\n"
        "      with:\n"
        '        prompt: "Beta task"\n'
    )
    repository = WorkflowDefinitionRepository(tmp_path / "api-state")
    definition = repository.create(
        mutation_request_id="layout-controller-api-create",
        source_yaml=source,
        max_live_codex_jobs=1,
    )
    app = Starlette(
        routes=create_workflow_definition_routes(
            repository,
            token=token,
            ui_port=18001,
            authorize=lambda request, expected_token: (
                request.headers.get("authorization") == f"Bearer {expected_token}"
            ),
        )
    )
    base = f"/ui-api/control/workflow-definitions/{definition.definition_id}/revisions/1"
    headers = {"authorization": f"Bearer {token}"}

    async def api_request(
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as api_client:
            if method == "GET":
                return await api_client.get(path, headers=headers)
            assert body is not None
            return await api_client.put(path, headers=headers, json=body)

    edge_key = WorkflowEdgeSelection("/do/0/alpha", "/do/1/beta", "sequence", "", 0).canonical_key
    first_port = "c1111111-1111-4111-8111-111111111111"
    second_port = "c2222222-2222-4222-8222-222222222222"
    initial_layout: dict[str, object] = {
        "schema_version": 2,
        "scopes": {"/do": {"/do/0/alpha": {"x": 160, "y": 220}}},
        "custom_ports_by_scope": {
            "/do": {
                "/do/0/alpha": {first_port: {"u": 0.25, "v": 0.75}},
                "/do/1/beta": {second_port: {"u": 0.75, "v": 0.25}},
            }
        },
        "edge_endpoint_overrides_by_scope": {
            "/do": {
                edge_key: {
                    "source": f"custom:{first_port}",
                    "target": f"custom:{second_port}",
                }
            }
        },
    }
    create_response = asyncio.run(
        api_request(
            "PUT",
            base + "/layout",
            body={"expected_layout_revision": 0, "layout": initial_layout},
        )
    )
    assert create_response.status_code == 200, create_response.text
    assert create_response.json()["schema_version"] == 2
    assert create_response.json()["layout"] == initial_layout
    readback_response = asyncio.run(api_request("GET", base + "/layout"))
    assert readback_response.status_code == 200
    assert readback_response.json() == create_response.json()

    _window, client, adapter = managed_controller()
    _load_one_definition(
        client,
        adapter,
        definition_id=definition.definition_id,
        revision=1,
        source=source,
    )
    adapter.controller.refresh_layout()
    initial_get = client.calls[-1]
    assert initial_get[0] == "layout"
    client.succeed(initial_get, 200, readback_response.json())

    widget = adapter.dialog.graph_widget
    assert widget._saved_layout_snapshot() is not None
    assert (
        widget._saved_layout_snapshot()["custom_ports_by_scope"]
        == initial_layout["custom_ports_by_scope"]
    )
    assert (
        widget._saved_layout_snapshot()["edge_endpoint_overrides_by_scope"]
        == initial_layout["edge_endpoint_overrides_by_scope"]
    )
    widget.set_layout_editing_enabled(True)
    pointer = "/do/0/alpha"
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    moved = widget.node_items[pointer].pos() + QPointF(60, 40)
    assert widget._apply_layout_preview_positions({pointer: moved})
    widget._finish_layout_preview(before)
    adapter.controller.save_layout()

    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    saved_id, saved_definition_revision, expected_layout_revision, saved_snapshot = save_call[3]
    assert (saved_id, saved_definition_revision, expected_layout_revision) == (
        definition.definition_id,
        1,
        1,
    )
    assert saved_snapshot["custom_ports_by_scope"] == initial_layout["custom_ports_by_scope"]
    assert (
        saved_snapshot["edge_endpoint_overrides_by_scope"]
        == initial_layout["edge_endpoint_overrides_by_scope"]
    )
    save_response = asyncio.run(
        api_request(
            "PUT",
            base + "/layout",
            body={
                "expected_layout_revision": expected_layout_revision,
                "layout": saved_snapshot,
            },
        )
    )
    assert save_response.status_code == 200, save_response.text
    assert save_response.json()["schema_version"] == 2
    client.succeed(save_call, 200, save_response.json())
    assert widget.saved_layout_revision == 2
    assert not widget.layout_preview_dirty
    assert widget._saved_layout_snapshot() == save_response.json()["layout"]

    adapter.controller.refresh_layout()
    refresh_call = client.calls[-1]
    assert refresh_call[0] == "layout"
    refresh_response = asyncio.run(api_request("GET", base + "/layout"))
    assert refresh_response.status_code == 200
    assert refresh_response.json()["schema_version"] == 2
    client.succeed(refresh_call, 200, refresh_response.json())
    assert widget.saved_layout_revision == 2
    assert not widget.layout_preview_dirty
    assert widget._saved_layout_snapshot() == refresh_response.json()["layout"]
    assert (
        widget._saved_layout_snapshot()["custom_ports_by_scope"]
        == initial_layout["custom_ports_by_scope"]
    )
    assert (
        widget._saved_layout_snapshot()["edge_endpoint_overrides_by_scope"]
        == initial_layout["edge_endpoint_overrides_by_scope"]
    )


def test_flow_relayout_removes_coordinate_only_overrides_across_scopes_and_saves(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000068"
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - loop:",
            '      for: {in: "${ .items }", each: item}',
            "      do:",
            "        - inside: {set: {value: 1}}",
            "  - after: {set: {value: 2}}",
        )
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1, source=source)
    widget = adapter.dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    loop = next(node for node in model.nodes if node.name == "loop")
    child = next(node for node in model.nodes if node.name == "inside")
    after = next(node for node in model.nodes if node.name == "after")
    child_scope = loop.child_scope
    assert child_scope is not None and child.scope_pointer == child_scope
    baseline = {
        "schema_version": 1,
        "scopes": {
            "/do": {
                loop.pointer: {"x": 920, "y": -240},
                after.pointer: {"x": 1_180, "y": 180},
            },
            child_scope: {child.pointer: {"x": -420, "y": 560}},
        },
    }
    assert widget.apply_saved_layout_baseline(definition_id, 1, 4, baseline) == "applied"
    widget.set_layout_editing_enabled(True)
    assert widget.layout_source_eligible
    assert widget.saved_layout_revision == 4

    assert widget.select_node(after.pointer)
    before = widget._capture_layout_preview_states(
        {after.pointer: widget.node_items[after.pointer].pos()}
    )
    preview_position = widget.node_items[after.pointer].pos() + QPointF(-80, 100)
    assert widget._apply_layout_preview_positions({after.pointer: preview_position})
    widget._finish_layout_preview(before)
    preview_before_relayout = widget.layout_preview_snapshot()
    assert preview_before_relayout is not None
    assert preview_before_relayout["scopes"][child_scope][child.pointer] == {
        "x": -420,
        "y": 560,
    }

    assert widget.reset_layout_coordinates_preview()
    empty_preview = {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {},
        "edge_endpoint_overrides_by_scope": {},
    }
    assert widget.layout_preview_snapshot() == empty_preview
    assert widget.undo_layout_preview()
    assert widget.layout_preview_snapshot() == preview_before_relayout
    assert widget.redo_layout_preview()
    assert widget.layout_preview_snapshot() == empty_preview

    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    saved_definition_id, saved_revision, expected_layout_revision, saved_layout = save_call[3]
    assert (saved_definition_id, saved_revision, expected_layout_revision) == (definition_id, 1, 4)
    assert saved_layout == empty_preview
    client.succeed(save_call, 200, _layout_snapshot_response(definition_id, 1, 5, empty_preview))

    assert widget.saved_layout_revision == 5
    assert widget._saved_layout_nodes == {}
    assert not widget.layout_preview_dirty


def test_while_child_layout_drag_save_and_definition_reload_keep_both_scopes(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    sample_id = "00000000-0000-4000-8000-000000000061"
    other_id = "00000000-0000-4000-8000-000000000062"
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: Sample-While, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - initialize-iteration: {set: {value: 0}}",
            "  - while-loop:",
            "      metadata:",
            "        codexbridge-loop:",
            "          version: 1",
            "          mode: while",
            '          condition: "${ $cbvars.workflow.iteration < 3 }"',
            "          max_iterations: 3",
            "      do:",
            "        - increment-iteration: {set: {value: 1}}",
            "  - result: {set: {value: 1}}",
            "",
        )
    )
    other_source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: Other, version: 1.0.0}\n"
        "do:\n  - other: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(sample_id, 2), _summary(other_id, 1)], "next_cursor": None},
    )
    adapter.controller._select_definition(sample_id)
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    client.succeed(detail_call, 200, _detail(sample_id, 2, source))
    initial_layout_call = client.calls[-1]
    assert initial_layout_call[0] == "layout"
    child_scope = "/do/1/while-loop/do"
    loop_pointer = "/do/1/while-loop"
    child_pointer = f"{child_scope}/0/increment-iteration"
    initial_scopes: dict[str, object] = {
        "/do": {
            loop_pointer: {"x": 240.0, "y": 40.0},
            child_pointer: {"x": 480.0, "y": 220.0, "shape": "diamond"},
        },
        child_scope: {},
    }
    client.succeed(
        initial_layout_call,
        200,
        _layout(sample_id, 2, initial_scopes, layout_revision=5),
    )

    widget = adapter.dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    assert model.node(child_pointer).scope_pointer == child_scope
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    widget.graph_view.set_snap_enabled(False)
    widget._expanded_loop_pointers.add(loop_pointer)
    widget._rebuild(preserve_view=False)
    assert widget._visible_items[f"@loop:{loop_pointer}:start"].pos() == QPointF(240.0, 40.0)
    adapter.dialog.draft_tabs.setCurrentWidget(widget)
    adapter.dialog.show()
    widget.resize(1_020, 700)
    widget.show()
    app = _app()
    app.processEvents()

    before = QPointF(widget.node_items[child_pointer].pos())
    assert widget.node_items[child_pointer]._shape == "diamond"
    _drag_layout_item(widget, child_pointer, QPointF(-360.0, 0.0))

    moved = QPointF(widget.node_items[child_pointer].pos())
    assert moved != before
    assert widget.layout_preview_dirty
    assert widget.current_scope_pointer == "/do"
    preview = widget.layout_preview_snapshot()
    assert preview is not None
    assert preview["scopes"]["/do"][child_pointer] == {
        "x": moved.x(),
        "y": moved.y(),
        "shape": "diamond",
    }
    assert child_pointer not in preview["scopes"].get(child_scope, {})
    assert f"@loop:{loop_pointer}:start" in preview["scopes"]["/do"]
    assert f"@loop:{loop_pointer}:end" in preview["scopes"]["/do"]
    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    saved_sample_id, saved_revision, expected_revision, saved_snapshot = save_call[3]
    assert (saved_sample_id, saved_revision, expected_revision) == (sample_id, 2, 5)
    assert saved_snapshot == preview
    client.succeed(save_call, 200, _layout_snapshot_response(sample_id, 2, 6, saved_snapshot))

    assert widget.saved_layout_revision == 6
    assert not widget.layout_preview_dirty
    assert widget.current_scope_pointer == "/do"
    assert widget.node_items[child_pointer].pos() == moved

    assert widget.select_node(loop_pointer)
    widget.open_child_scope_button.click()
    app.processEvents()
    assert widget.current_scope_pointer == child_scope
    child_direct_initial = QPointF(widget.node_items[child_pointer].pos())
    child_direct_shape = widget.node_items[child_pointer]._shape
    assert child_direct_shape != "diamond"
    assert child_direct_initial != moved
    _drag_layout_item(widget, child_pointer, QPointF(220.0, 120.0))
    child_moved = QPointF(widget.node_items[child_pointer].pos())
    assert child_moved != child_direct_initial and child_moved != moved
    child_preview = widget.layout_preview_snapshot()
    assert child_preview is not None
    assert child_preview["scopes"]["/do"][child_pointer] == {
        "x": moved.x(),
        "y": moved.y(),
        "shape": "diamond",
    }
    assert child_preview["scopes"][child_scope][child_pointer] == {
        "x": child_moved.x(),
        "y": child_moved.y(),
    }
    adapter.controller.save_layout()
    child_save_call = client.calls[-1]
    assert child_save_call[0] == "layout_save"
    assert child_save_call[3][2] == 6
    assert child_save_call[3][3] == child_preview
    client.succeed(child_save_call, 200, _layout_snapshot_response(sample_id, 2, 7, child_preview))
    assert widget.saved_layout_revision == 7 and not widget.layout_preview_dirty
    assert widget.node_items[child_pointer].pos() == child_moved
    widget.scope_up_button.click()
    app.processEvents()
    assert widget.current_scope_pointer == "/do"
    assert widget.node_items[child_pointer].pos() == moved
    assert widget.select_node(loop_pointer)
    widget.open_child_scope_button.click()
    app.processEvents()
    assert widget.current_scope_pointer == child_scope
    assert widget.node_items[child_pointer].pos() == child_moved
    assert widget.node_items[child_pointer]._shape == child_direct_shape
    widget.scope_up_button.click()
    app.processEvents()

    adapter.controller._select_definition(other_id)
    other_detail_call = client.calls[-1]
    assert other_detail_call[0] == "detail"
    client.succeed(other_detail_call, 200, _detail(other_id, 1, other_source))
    other_layout_call = client.calls[-1]
    assert other_layout_call[0] == "layout"
    client.succeed(other_layout_call, 200, _layout(other_id, 1))
    assert adapter.dialog.current_definition_id == other_id

    adapter.controller._select_definition(sample_id)
    reload_detail_call = client.calls[-1]
    assert reload_detail_call[0] == "detail"
    client.succeed(reload_detail_call, 200, _detail(sample_id, 2, source))
    reload_layout_call = client.calls[-1]
    assert reload_layout_call[0] == "layout"
    client.succeed(
        reload_layout_call, 200, _layout_snapshot_response(sample_id, 2, 7, child_preview)
    )
    assert widget.saved_layout_revision == 7
    assert widget._saved_layout_nodes[("/do", f"@loop:{loop_pointer}:start")] is not None
    assert widget._saved_layout_nodes[("/do", child_pointer)] == {
        "x": moved.x(),
        "y": moved.y(),
        "shape": "diamond",
    }
    assert widget._saved_layout_nodes[(child_scope, child_pointer)] == {
        "x": child_moved.x(),
        "y": child_moved.y(),
    }
    widget._expanded_loop_pointers.add(loop_pointer)
    widget._rebuild(preserve_view=False)
    assert widget.current_scope_pointer == "/do"
    assert widget.node_items[child_pointer].pos() == moved
    assert widget.node_items[child_pointer]._shape == "diamond"
    _assert_scope_marker_labels_follow(widget, ("@scope:/do:entry", "@scope:/do:exit"))
    assert widget.select_node(loop_pointer)
    widget.open_child_scope_button.click()
    app.processEvents()
    assert widget.current_scope_pointer == child_scope
    assert widget.node_items[child_pointer].pos() == child_moved


def test_direct_child_scope_layout_save_keeps_dragged_position_through_reload(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    sample_id = "00000000-0000-4000-8000-000000000071"
    other_id = "00000000-0000-4000-8000-000000000072"
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: Sample-While, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - initialize-iteration: {set: {value: 0}}",
            "  - while-loop:",
            "      metadata:",
            "        codexbridge-loop:",
            "          version: 1",
            "          mode: while",
            '          condition: "${ $cbvars.workflow.iteration < 3 }"',
            "          max_iterations: 3",
            "      do:",
            "        - increment-iteration: {set: {value: 1}}",
            "  - result: {set: {value: 1}}",
            "",
        )
    )
    other_source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: Other, version: 1.0.0}\n"
        "do:\n  - other: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(sample_id, 2), _summary(other_id, 1)], "next_cursor": None},
    )
    adapter.controller._select_definition(sample_id)
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    client.succeed(detail_call, 200, _detail(sample_id, 2, source))
    initial_layout_call = client.calls[-1]
    assert initial_layout_call[0] == "layout"
    child_scope = "/do/1/while-loop/do"
    loop_pointer = "/do/1/while-loop"
    child_pointer = f"{child_scope}/0/increment-iteration"
    initial_scopes: dict[str, object] = {
        "/do": {loop_pointer: {"x": 240.0, "y": 40.0}},
        child_scope: {},
    }
    client.succeed(
        initial_layout_call,
        200,
        _layout(sample_id, 2, initial_scopes, layout_revision=5),
    )

    widget = adapter.dialog.graph_widget
    model = widget.model
    assert model is not None and model.error is None
    assert model.node(child_pointer).scope_pointer == child_scope
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    widget.graph_view.set_snap_enabled(False)
    assert widget.current_scope_pointer == "/do"
    assert widget.select_node(loop_pointer)
    widget.open_child_scope_button.click()
    assert widget.current_scope_pointer == child_scope

    adapter.dialog.draft_tabs.setCurrentWidget(widget)
    adapter.dialog.show()
    widget.resize(1_020, 700)
    widget.show()
    app = _app()
    app.processEvents()

    before = QPointF(widget.node_items[child_pointer].pos())
    view = widget.graph_view
    entry_id = f"@scope:{child_scope}:entry"
    exit_id = f"@scope:{child_scope}:exit"

    def boundary_geometry() -> dict[str, QPointF]:
        entry_item = widget._visible_items.get(entry_id)
        exit_item = widget._visible_items.get(exit_id)
        assert entry_item is not None
        assert exit_item is not None
        node_center = widget.node_items[child_pointer].sceneBoundingRect().center()
        entry_center = entry_item.sceneBoundingRect().center()
        exit_center = exit_item.sceneBoundingRect().center()
        return {
            "node": node_center,
            "entry": entry_center,
            "exit": exit_center,
            "entry_relative": entry_center - node_center,
            "exit_relative": exit_center - node_center,
        }

    geometry_before_drag = boundary_geometry()
    _drag_layout_item(widget, child_pointer, QPointF(-120.0, 0.0))

    moved = QPointF(widget.node_items[child_pointer].pos())
    assert moved != before
    assert widget.layout_preview_dirty
    assert widget.current_scope_pointer == child_scope
    geometry_after_drag = boundary_geometry()
    assert geometry_after_drag["entry"] == geometry_before_drag["entry"]
    assert geometry_after_drag["exit"] == geometry_before_drag["exit"]
    assert geometry_after_drag["entry_relative"] != geometry_before_drag["entry_relative"]
    assert geometry_after_drag["exit_relative"] != geometry_before_drag["exit_relative"]
    moved_view_offset = (
        view.mapFromScene(widget.node_items[child_pointer].sceneBoundingRect().center())
        - view.viewport().rect().center()
    )
    moved_view_scene_center = view.mapToScene(view.viewport().rect().center())
    preview = widget.layout_preview_snapshot()
    assert preview is not None
    assert preview["scopes"][child_scope][child_pointer] == {"x": moved.x(), "y": moved.y()}
    assert preview["scopes"][child_scope][entry_id] == {
        "x": widget._visible_items[entry_id].pos().x(),
        "y": widget._visible_items[entry_id].pos().y(),
    }
    assert preview["scopes"][child_scope][exit_id] == {
        "x": widget._visible_items[exit_id].pos().x(),
        "y": widget._visible_items[exit_id].pos().y(),
    }

    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    saved_definition_id, saved_revision, expected_layout_revision, saved_snapshot = save_call[3]
    assert (saved_definition_id, saved_revision, expected_layout_revision) == (sample_id, 2, 5)
    assert saved_snapshot == preview
    client.succeed(save_call, 200, _layout_snapshot_response(sample_id, 2, 6, saved_snapshot))
    QTest.qWait(15)
    app.processEvents()

    assert widget.saved_layout_revision == 6
    assert not widget.layout_preview_dirty
    assert widget.current_scope_pointer == child_scope
    assert widget.node_items[child_pointer].pos() == moved
    view_offset_after_save = (
        view.mapFromScene(widget.node_items[child_pointer].sceneBoundingRect().center())
        - view.viewport().rect().center()
    )
    assert (
        max(
            abs(view_offset_after_save.x() - moved_view_offset.x()),
            abs(view_offset_after_save.y() - moved_view_offset.y()),
        )
        <= 2
    ), (
        view_offset_after_save,
        moved_view_offset,
        view.mapToScene(view.viewport().rect().center()),
        moved_view_scene_center,
    )
    geometry_after_save = boundary_geometry()
    assert geometry_after_save == geometry_after_drag

    widget.refresh()
    app.processEvents()
    assert widget.current_scope_pointer == child_scope
    assert widget.node_items[child_pointer].pos() == moved
    geometry_after_graph_update = boundary_geometry()
    assert geometry_after_graph_update == geometry_after_save

    widget.scope_up_button.click()
    app.processEvents()
    assert widget.current_scope_pointer == "/do"
    widget._expanded_loop_pointers.add(loop_pointer)
    widget._rebuild(preserve_view=False)
    parent_context_position = QPointF(widget.node_items[child_pointer].pos())
    assert parent_context_position != moved
    assert widget.select_node(loop_pointer)
    widget.open_child_scope_button.click()
    app.processEvents()
    assert widget.current_scope_pointer == child_scope
    assert widget.node_items[child_pointer].pos() == moved
    geometry_after_scope_switch = boundary_geometry()
    assert geometry_after_scope_switch == geometry_after_graph_update

    adapter.controller._select_definition(other_id)
    other_detail_call = client.calls[-1]
    assert other_detail_call[0] == "detail"
    client.succeed(other_detail_call, 200, _detail(other_id, 1, other_source))
    other_layout_call = client.calls[-1]
    assert other_layout_call[0] == "layout"
    client.succeed(other_layout_call, 200, _layout(other_id, 1))
    assert adapter.dialog.current_definition_id == other_id

    adapter.controller._select_definition(sample_id)
    reload_detail_call = client.calls[-1]
    assert reload_detail_call[0] == "detail"
    client.succeed(reload_detail_call, 200, _detail(sample_id, 2, source))
    reload_layout_call = client.calls[-1]
    assert reload_layout_call[0] == "layout"
    client.succeed(
        reload_layout_call, 200, _layout_snapshot_response(sample_id, 2, 6, saved_snapshot)
    )
    assert widget.saved_layout_revision == 6
    assert widget._saved_layout_nodes[("/do", loop_pointer)] == {"x": 240.0, "y": 40.0}
    assert widget._saved_layout_nodes[(child_scope, child_pointer)] == {
        "x": moved.x(),
        "y": moved.y(),
    }
    widget._expanded_loop_pointers.add(loop_pointer)
    widget._rebuild(preserve_view=False)
    assert widget.node_items[child_pointer].pos() == parent_context_position
    assert widget.select_node(loop_pointer)
    widget.open_child_scope_button.click()
    app.processEvents()
    assert widget.current_scope_pointer == child_scope
    assert widget.node_items[child_pointer].pos() == moved
    geometry_after_definition_reload = boundary_geometry()
    assert geometry_after_definition_reload == geometry_after_graph_update


def test_scope_and_loop_endpoints_move_independently_and_persist_with_history(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000081"
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: Sample-While, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - loop:",
            "      metadata:",
            "        codexbridge-loop:",
            "          version: 1",
            "          mode: while",
            '          condition: "${ true }"',
            "          max_iterations: 2",
            "      do:",
            "        - child: {set: {value: 1}}",
            "  - after: {set: {value: 2}}",
            "",
        )
    )
    _load_one_definition(client, adapter, definition_id=definition_id, source=source)
    widget = adapter.dialog.graph_widget
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    widget.graph_view.set_snap_enabled(False)
    adapter.dialog.draft_tabs.setCurrentWidget(widget)
    adapter.dialog.show()
    widget.resize(1_020, 700)
    widget.show()
    app = _app()
    app.processEvents()

    model = widget.model
    assert model is not None and model.error is None
    loop = next(node for node in model.nodes if node.name == "loop")
    entry_id = "@scope:/do:entry"
    exit_id = "@scope:/do:exit"
    scope_marker_ids = (entry_id, exit_id)
    start_id = f"@loop:{loop.pointer}:start"
    end_id = f"@loop:{loop.pointer}:end"
    original = {
        display_id: QPointF(widget._visible_items[display_id].pos())
        for display_id in (entry_id, exit_id, start_id, end_id)
    }

    _click_layout_item(widget, entry_id, Qt.KeyboardModifier.ControlModifier)
    _click_layout_item(widget, exit_id, Qt.KeyboardModifier.ControlModifier)
    assert widget._movable_pointers_from_selected_items() == {entry_id, exit_id}
    scope_delta = QPointF(120.0, 80.0)
    _drag_layout_item(widget, entry_id, scope_delta, Qt.KeyboardModifier.ControlModifier)
    observed_scope_delta = widget._visible_items[entry_id].pos() - original[entry_id]
    _assert_point_near(observed_scope_delta, scope_delta)
    _assert_point_near(
        QPointF(widget._visible_items[exit_id].pos()),
        original[exit_id] + observed_scope_delta,
    )
    assert widget._visible_items[start_id].pos() == original[start_id]
    assert widget._visible_items[end_id].pos() == original[end_id]
    _assert_scope_marker_labels_follow(widget, scope_marker_ids)
    assert widget.undo_layout_preview()
    assert widget._visible_items[entry_id].pos() == original[entry_id]
    assert widget._visible_items[exit_id].pos() == original[exit_id]
    _assert_scope_marker_labels_follow(widget, scope_marker_ids)
    assert all(
        (widget.current_scope_pointer, display_id) not in widget._layout_preview_positions
        for display_id in scope_marker_ids
    )
    assert widget.redo_layout_preview()
    assert widget._visible_items[entry_id].pos() == original[entry_id] + observed_scope_delta
    assert widget._visible_items[exit_id].pos() == original[exit_id] + observed_scope_delta
    _assert_scope_marker_labels_follow(widget, scope_marker_ids)
    assert all(
        (widget.current_scope_pointer, display_id) in widget._layout_preview_positions
        for display_id in scope_marker_ids
    )

    start_delta = QPointF(160.0, 120.0)
    _drag_layout_item(widget, start_id, start_delta)
    moved_start = QPointF(widget._visible_items[start_id].pos())
    _assert_point_near(moved_start, original[start_id] + start_delta)
    assert widget._visible_items[end_id].pos() == original[end_id]
    assert widget.undo_layout_preview()
    assert widget._visible_items[start_id].pos() == original[start_id]
    assert widget.redo_layout_preview()
    assert widget._visible_items[start_id].pos() == moved_start
    end_delta = QPointF(-180.0, 140.0)
    _drag_layout_item(widget, end_id, end_delta)
    moved_end = QPointF(widget._visible_items[end_id].pos())
    _assert_point_near(moved_end, original[end_id] + end_delta)

    moved_scope = {
        display_id: QPointF(widget._visible_items[display_id].pos())
        for display_id in scope_marker_ids
    }
    assert widget._visible_items[start_id].pos() == moved_start

    preview = widget.layout_preview_snapshot()
    assert preview is not None
    root_snapshot = preview["scopes"]["/do"]
    for display_id, position in (
        (entry_id, moved_scope[entry_id]),
        (exit_id, moved_scope[exit_id]),
        (start_id, moved_start),
        (end_id, moved_end),
    ):
        assert root_snapshot[display_id] == {"x": position.x(), "y": position.y()}

    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    assert save_call[3][2] == 0
    assert save_call[3][3] == preview
    client.succeed(save_call, 200, _layout_snapshot_response(definition_id, 2, 1, preview))
    assert widget.saved_layout_revision == 1 and not widget.layout_preview_dirty
    for display_id, position in (
        (entry_id, moved_scope[entry_id]),
        (exit_id, moved_scope[exit_id]),
        (start_id, moved_start),
        (end_id, moved_end),
    ):
        assert widget._visible_items[display_id].pos() == position
    _assert_scope_marker_labels_follow(widget, scope_marker_ids)

    widget._rebuild(preserve_view=True)
    _assert_scope_marker_labels_follow(widget, scope_marker_ids)

    assert widget.reset_layout_preview()
    assert widget.layout_preview_dirty
    assert widget.layout_preview_snapshot() == {
        "schema_version": 2,
        "scopes": {},
        "custom_ports_by_scope": {},
        "edge_endpoint_overrides_by_scope": {},
    }
    assert widget.discard_layout_preview()
    assert not widget.layout_preview_dirty
    assert widget.layout_preview_snapshot() == preview
    for display_id, position in (
        (entry_id, moved_scope[entry_id]),
        (exit_id, moved_scope[exit_id]),
        (start_id, moved_start),
        (end_id, moved_end),
    ):
        assert widget._visible_items[display_id].pos() == position
    _assert_scope_marker_labels_follow(widget, scope_marker_ids)


def test_layout_conflict_requires_explicit_refresh_and_preserves_preview(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000052"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1, source=source)
    widget = adapter.dialog.graph_widget
    pointer = "/do/0/first"
    widget.set_layout_editing_enabled(True)
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    preview_position = widget.node_items[pointer].pos() + QPointF(-180, 100)
    assert widget._apply_layout_preview_positions({pointer: preview_position})
    widget._finish_layout_preview(before)

    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    client.fail(save_call, 409, "layout_conflict")
    put_count = sum(call[0] == "layout_save" for call in client.calls)
    assert widget.layout_preview_dirty
    assert widget.node_items[pointer].pos() == preview_position
    assert adapter.dialog.editor.layout_refresh_required
    assert adapter.dialog.status_label.text() == tr(
        "Saved layout changed elsewhere; refresh before saving again"
    )

    adapter.controller.save_layout()
    assert sum(call[0] == "layout_save" for call in client.calls) == put_count

    adapter.controller.refresh_layout()
    refresh_call = client.calls[-1]
    assert refresh_call[0] == "layout"
    client.succeed(refresh_call, 200, _layout(definition_id, 1, layout_revision=1))
    assert widget.saved_layout_revision == 1
    assert not adapter.dialog.editor.layout_refresh_required
    assert widget.layout_preview_dirty
    assert widget.node_items[pointer].pos() == preview_position

    adapter.controller.save_layout()
    retry_call = client.calls[-1]
    assert retry_call[0] == "layout_save"
    assert retry_call[3][2] == 1


def test_unknown_layout_save_requires_get_before_explicit_retry(managed_controller: Any) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000053"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1, source=source)
    widget = adapter.dialog.graph_widget
    pointer = "/do/0/first"
    widget.set_layout_editing_enabled(True)
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    preview_position = widget.node_items[pointer].pos() + QPointF(60, 40)
    assert widget._apply_layout_preview_positions({pointer: preview_position})
    widget._finish_layout_preview(before)

    adapter.controller.save_layout()
    save_call = client.calls[-1]
    client.fail(save_call, 503, "repository_unavailable")
    put_count = sum(call[0] == "layout_save" for call in client.calls)
    assert widget.layout_preview_dirty
    assert adapter.dialog.editor.layout_refresh_required
    assert adapter.dialog.status_label.text() == tr(
        "Saved layout save result is unknown; refresh before retrying"
    )

    adapter.controller.save_layout()
    assert sum(call[0] == "layout_save" for call in client.calls) == put_count
    adapter.controller.refresh_layout()
    refresh_call = client.calls[-1]
    assert refresh_call[0] == "layout"
    client.succeed(refresh_call, 200, _layout(definition_id, 1, layout_revision=1))
    assert not adapter.dialog.editor.layout_refresh_required
    assert widget.layout_preview_dirty


def test_layout_noop_save_is_not_sent_and_dirty_preview_prompts_before_definition_switch(
    managed_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000055"
    other_id = "00000000-0000-4000-8000-000000000056"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {
            "definitions": [_summary(definition_id, 1), _summary(other_id, 1)],
            "next_cursor": None,
        },
    )
    client.succeed(client.calls[-1], 200, _detail(definition_id, 1, source))
    client.succeed(client.calls[-1], 200, _layout(definition_id, 1))
    widget = adapter.dialog.graph_widget
    widget.set_layout_editing_enabled(True)
    adapter.controller.save_layout()
    assert not any(call[0] == "layout_save" for call in client.calls)

    pointer = "/do/0/first"
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    position = widget.node_items[pointer].pos() + QPointF(100, -60)
    assert widget._apply_layout_preview_positions({pointer: position})
    widget._finish_layout_preview(before)
    prompts: list[str] = []
    monkeypatch.setattr(
        adapter.dialog,
        "confirm_discard",
        lambda action: prompts.append(action) or False,
    )
    definition_list = adapter.dialog.definition_list_widget
    other_item = definition_list._item_for_definition(other_id)
    assert other_item is not None
    adapter.dialog.show()
    call_count = len(client.calls)
    QTest.mouseClick(
        definition_list.definition_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=definition_list.definition_list.visualItemRect(other_item).center(),
    )
    _app().processEvents()

    assert prompts == [tr("changing definitions")]
    assert adapter.dialog.current_definition_id == definition_id
    assert widget.layout_preview_dirty
    assert definition_list.selected_definition_id == definition_id
    current_item = definition_list.definition_list.currentItem()
    assert current_item is not None
    assert current_item.data(Qt.ItemDataRole.UserRole) == definition_id
    assert [
        item.data(Qt.ItemDataRole.UserRole)
        for item in definition_list.definition_list.selectedItems()
    ] == [definition_id]
    assert len(client.calls) == call_count


def test_accepted_switch_after_cancel_keeps_new_selection_and_does_not_apply_stale_restore(
    managed_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000060"
    cancelled_id = "00000000-0000-4000-8000-000000000061"
    accepted_id = "00000000-0000-4000-8000-000000000062"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    list_call = client.calls[-1]
    client.succeed(
        list_call,
        200,
        {
            "definitions": [
                _summary(definition_id, 1),
                _summary(cancelled_id, 1),
                _summary(accepted_id, 1),
            ],
            "next_cursor": None,
        },
    )
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    client.succeed(detail_call, 200, _detail(definition_id, 1, source))
    layout_call = client.calls[-1]
    assert layout_call[0] == "layout"
    client.succeed(layout_call, 200, _layout(definition_id, 1))

    widget = adapter.dialog.graph_widget
    widget.set_layout_editing_enabled(True)
    pointer = "/do/0/first"
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    position = widget.node_items[pointer].pos() + QPointF(100, 80)
    assert widget._apply_layout_preview_positions({pointer: position})
    widget._finish_layout_preview(before)

    confirm_results = iter((False, True))
    monkeypatch.setattr(
        adapter.dialog,
        "confirm_discard",
        lambda _action: next(confirm_results),
    )
    definition_list = adapter.dialog.definition_list_widget
    cancelled_item = definition_list._item_for_definition(cancelled_id)
    accepted_item = definition_list._item_for_definition(accepted_id)
    assert cancelled_item is not None and accepted_item is not None
    adapter.dialog.show()

    QTest.mouseClick(
        definition_list.definition_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=definition_list.definition_list.visualItemRect(cancelled_item).center(),
    )
    assert definition_list._selection_restore_timer.isActive()
    QTest.mouseClick(
        definition_list.definition_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=definition_list.definition_list.visualItemRect(accepted_item).center(),
    )
    _app().processEvents()

    current_item = definition_list.definition_list.currentItem()
    assert current_item is not None
    assert current_item.data(Qt.ItemDataRole.UserRole) == accepted_id
    assert [
        item.data(Qt.ItemDataRole.UserRole)
        for item in definition_list.definition_list.selectedItems()
    ] == [accepted_id]
    assert definition_list.selected_definition_id == accepted_id
    assert not widget.layout_preview_dirty
    detail_calls = [call for call in client.calls if call[0] == "detail"]
    assert len(detail_calls) == 2
    assert detail_calls[-1][3] == (accepted_id, None)


def test_invalid_layout_save_response_keeps_preview_and_requires_refresh(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000057"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1, source=source)
    widget = adapter.dialog.graph_widget
    widget.set_layout_editing_enabled(True)
    pointer = "/do/0/first"
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    position = widget.node_items[pointer].pos() + QPointF(80, 100)
    assert widget._apply_layout_preview_positions({pointer: position})
    widget._finish_layout_preview(before)
    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    other_definition_id = "00000000-0000-4000-8000-000000000058"
    client.succeed(
        save_call,
        200,
        _layout(other_definition_id, 1, layout_revision=1),
    )

    assert widget.layout_preview_dirty
    assert widget.node_items[pointer].pos() == position
    assert widget.saved_layout_revision == 0
    assert adapter.dialog.editor.layout_refresh_required
    assert adapter.dialog.current_definition_id == definition_id
    assert other_definition_id != definition_id


def test_dirty_definition_source_blocks_layout_save_without_clearing_preview(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000059"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1, source=source)
    widget = adapter.dialog.graph_widget
    widget.set_layout_editing_enabled(True)
    pointer = "/do/0/first"
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    position = widget.node_items[pointer].pos() + QPointF(-40, 120)
    assert widget._apply_layout_preview_positions({pointer: position})
    widget._finish_layout_preview(before)
    adapter.dialog.yaml_editor.appendPlainText("# uncommitted definition source")

    call_count = len(client.calls)
    adapter.controller.save_layout()

    assert len(client.calls) == call_count
    assert widget.layout_preview_dirty
    assert not adapter.dialog.editor.layout_source_eligible
    assert adapter.dialog.status_label.text() == tr("Save layout only for a clean saved definition")


def test_controller_layout_failure_keeps_current_preview_and_is_nonblocking(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000015"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(definition_id, 1)], "next_cursor": None},
    )
    client.succeed(client.calls[-1], 200, _detail(definition_id, 1, source))
    empty_layout_call = client.calls[-1]
    assert empty_layout_call[0] == "layout"
    client.succeed(empty_layout_call, 200, _layout(definition_id, 1))

    widget = controller.dialog.graph_widget
    automatic_position = widget.node_items["/do/0/first"].pos()
    assert widget._saved_layout_definition_id == definition_id
    assert not widget._saved_layout_nodes

    controller.controller._select_latest()
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    client.succeed(detail_call, 200, _detail(definition_id, 1, source))
    layout_call = client.calls[-1]
    assert layout_call[0] == "layout"
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    assert widget.select_node("/do/0/first")
    preview_position = QPointF(700, 900)
    before = widget._capture_layout_preview_states(
        {"/do/0/first": widget.node_items["/do/0/first"].pos()}
    )
    assert widget._apply_layout_preview_positions({"/do/0/first": preview_position})
    widget._finish_layout_preview(before)
    client.fail(layout_call, 503, "repository_unavailable")

    assert widget.node_items["/do/0/first"].pos() == preview_position
    assert widget.node_items["/do/0/first"].pos() != automatic_position
    assert not widget.saved_layout_loaded
    assert widget.saved_layout_revision is None
    assert controller.dialog.status_label.text() == tr(
        "Saved layout is unavailable; the current preview is unchanged"
    )
    assert controller.dialog.run_saved_revision_button.isEnabled()


def test_delayed_layout_response_does_not_replace_preview_or_dirty_source(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000016"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(definition_id, 1)], "next_cursor": None},
    )
    client.succeed(client.calls[-1], 200, _detail(definition_id, 1, source))
    layout_call = client.calls[-1]
    assert layout_call[0] == "layout"

    widget = controller.dialog.graph_widget
    pointer = "/do/0/first"
    widget.set_read_only(False)
    widget.set_layout_editing_enabled(True)
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    preview_position = widget.node_items[pointer].pos() + QPointF(40, 20)
    assert widget._apply_layout_preview_positions({pointer: preview_position})
    widget._finish_layout_preview(before)
    client.succeed(
        layout_call,
        200,
        _layout(
            definition_id,
            1,
            {"/do": {pointer: {"x": -400, "y": -200}}},
            layout_revision=1,
        ),
    )
    assert widget.node_items[pointer].pos() == preview_position
    assert widget._saved_layout_definition_id is None
    assert not widget.saved_layout_loaded
    assert widget.saved_layout_revision is None

    controller.dialog.latest_button.click()
    detail_call = client.calls[-1]
    client.succeed(detail_call, 200, _detail(definition_id, 1, source))
    dirty_layout_call = client.calls[-1]
    controller.dialog.yaml_editor.appendPlainText("# unsaved source")
    assert controller.dialog.is_dirty
    client.succeed(
        dirty_layout_call,
        200,
        _layout(definition_id, 1, {"/do": {pointer: {"x": 900, "y": 800}}}, layout_revision=2),
    )
    assert widget._saved_layout_definition_id is None


def test_layout_response_after_move_press_before_move_keeps_active_gesture(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000054"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(definition_id, 1)], "next_cursor": None},
    )
    client.succeed(client.calls[-1], 200, _detail(definition_id, 1, source))
    layout_call = client.calls[-1]
    assert layout_call[0] == "layout"
    widget = adapter.dialog.graph_widget
    pointer = "/do/0/first"
    widget.set_layout_editing_enabled(True)
    item = widget.node_items[pointer]
    position = widget.graph_view.mapFromScene(item.mapToScene(item.boundingRect().center()))
    QTest.mousePress(widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(position))
    assert widget.graph_view.node_move_gesture_active

    client.succeed(
        layout_call,
        200,
        _layout(definition_id, 1, {"/do": {pointer: {"x": -400, "y": -200}}}, layout_revision=1),
    )

    assert widget._saved_layout_definition_id is None
    assert widget.graph_view.node_move_gesture_active
    QTest.mouseRelease(
        widget.graph_view.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(position)
    )
    assert not widget.graph_view.node_move_gesture_active
    assert widget._layout_refresh_required


def test_layout_response_from_previous_revision_is_ignored_after_revision_switch(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000017"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(definition_id, 2)], "next_cursor": None},
    )
    client.succeed(client.calls[-1], 200, _detail(definition_id, 2, source))
    old_layout_call = client.calls[-1]
    assert old_layout_call[0] == "layout"

    controller.dialog.revision_spin.setValue(1)
    historical_detail_call = client.calls[-1]
    assert historical_detail_call[0] == "detail"
    assert historical_detail_call[3] == (definition_id, 1)
    assert old_layout_call[1] in client.aborted
    client.succeed(
        old_layout_call,
        200,
        _layout(
            definition_id,
            2,
            {"/do": {"/do/0/first": {"x": 800, "y": 800}}},
            layout_revision=1,
        ),
    )
    assert controller.dialog.graph_widget._saved_layout_definition_id is None

    client.succeed(historical_detail_call, 200, _detail(definition_id, 1, source))
    layout_call = client.calls[-1]
    assert layout_call[0] == "layout"
    assert layout_call[3] == (definition_id, 1)
    client.succeed(
        layout_call,
        200,
        _layout(
            definition_id,
            1,
            {"/do": {"/do/0/first": {"x": -100, "y": 120}}},
            layout_revision=2,
        ),
    )
    assert controller.dialog.graph_widget._saved_layout_definition_revision == 1
    assert controller.dialog.graph_widget.node_items["/do/0/first"].pos() == QPointF(-100, 120)


def test_historical_layout_get_is_kept_but_direct_save_dispatch_is_rejected(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000071"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=2, source=source)

    adapter.dialog.revision_spin.setValue(1)
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail" and detail_call[3] == (definition_id, 1)
    client.succeed(detail_call, 200, _detail(definition_id, 1, source))
    layout_call = client.calls[-1]
    assert layout_call[0] == "layout" and layout_call[3] == (definition_id, 1)
    client.succeed(layout_call, 200, _layout(definition_id, 1))
    adapter.controller.refresh_layout()
    refresh_call = client.calls[-1]
    assert refresh_call[0] == "layout" and refresh_call[3] == (definition_id, 1)
    client.succeed(refresh_call, 200, _layout(definition_id, 1))

    widget = adapter.dialog.graph_widget
    assert adapter.dialog._selected_revision_read_only
    assert widget.layout_source_eligible
    widget.set_layout_editing_enabled(True)
    widget._layout_reset_all_preview = True
    widget._sync_layout_persistence_controls()
    save_count = sum(call[0] == "layout_save" for call in client.calls)
    adapter.controller.save_layout()
    assert sum(call[0] == "layout_save" for call in client.calls) == save_count

    adapter.dialog.revision_spin.setValue(2)
    latest_detail_call = client.calls[-1]
    assert latest_detail_call[0] == "detail" and latest_detail_call[3] == (definition_id, 2)
    client.succeed(latest_detail_call, 200, _detail(definition_id, 2, source))
    latest_layout_call = client.calls[-1]
    assert latest_layout_call[0] == "layout" and latest_layout_call[3] == (definition_id, 2)
    client.succeed(latest_layout_call, 200, _layout(definition_id, 2))
    assert not adapter.dialog._selected_revision_read_only
    assert not widget._read_only


def test_stale_definition_layout_response_is_not_reported_as_layout_cas_conflict(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000072"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1, source=source)
    widget = adapter.dialog.graph_widget
    widget.set_layout_editing_enabled(True)
    pointer = "/do/0/first"
    widget._layout_preview_positions[("/do", pointer)] = QPointF(600, 420)
    widget._sync_layout_persistence_controls()
    assert widget.layout_preview_dirty

    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    client.fail(save_call, 409, "definition_revision_not_latest")

    assert widget.layout_preview_dirty
    assert not adapter.dialog.editor.layout_refresh_required
    assert adapter.dialog.status_label.text() == tr("Load the latest revision before saving")
    assert sum(call[0] == "layout" for call in client.calls) == 1


def test_invalid_layout_payload_reports_fallback_without_blocking_saved_run(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000018"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(definition_id, 1)], "next_cursor": None},
    )
    client.succeed(client.calls[-1], 200, _detail(definition_id, 1, source))
    layout_call = client.calls[-1]
    invalid_payload = _layout(
        definition_id,
        1,
        {"/do": {"/do/0/first": {"x": 500, "y": 600}}},
        layout_revision=1,
    )
    invalid_layout = invalid_payload["layout"]
    assert isinstance(invalid_layout, dict)
    invalid_layout["schema_version"] = 2
    client.succeed(layout_call, 200, invalid_payload)

    assert controller.dialog.status_label.text() == tr(
        "Saved layout is unavailable; the current preview is unchanged"
    )
    assert controller.dialog.graph_widget._saved_layout_definition_id is None
    assert controller.dialog.run_saved_revision_button.isEnabled()


@pytest.mark.parametrize(("response_schema", "layout_schema"), [(3, 1), (2, 1)])
def test_layout_get_rejects_unknown_or_inconsistent_schema(
    managed_controller: Any, response_schema: int, layout_schema: int
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000078"
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1)
    layout_call = client.calls[-1]
    payload = _layout(definition_id, 1, layout_revision=1)
    payload["schema_version"] = response_schema
    layout = payload["layout"]
    assert isinstance(layout, dict)
    layout["schema_version"] = layout_schema

    client.succeed(layout_call, 200, payload)

    assert adapter.dialog.graph_widget._saved_layout_definition_id is None
    assert adapter.dialog.status_label.text() == tr(
        "Saved layout is unavailable; the current preview is unchanged"
    )


@pytest.mark.parametrize(("response_schema", "layout_schema"), [(3, 2), (1, 2)])
def test_layout_put_rejects_unknown_or_inconsistent_schema_without_committing_preview(
    managed_controller: Any, response_schema: int, layout_schema: int
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000079"
    source = (
        "document: {dsl: 1.0.3, namespace: codexbridge, name: graph, version: 1.0.0}\n"
        "evaluate: {language: jq, mode: strict}\n"
        "do:\n  - first: {set: {value: 1}}\n"
    )
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1, source=source)

    widget = adapter.dialog.graph_widget
    widget.set_layout_editing_enabled(True)
    pointer = "/do/0/first"
    assert widget.select_node(pointer)
    before = widget._capture_layout_preview_states({pointer: widget.node_items[pointer].pos()})
    moved = widget.node_items[pointer].pos() + QPointF(80, 60)
    assert widget._apply_layout_preview_positions({pointer: moved})
    widget._finish_layout_preview(before)
    port_id = "c3333333-3333-4333-8333-333333333333"
    widget._layout_preview_custom_ports_by_scope = {
        "/do": {pointer: {port_id: {"u": 0.3, "v": 0.7}}}
    }
    assert widget.layout_preview_dirty
    adapter.controller.save_layout()
    save_call = client.calls[-1]
    assert save_call[0] == "layout_save"
    snapshot = save_call[3][3]
    assert snapshot["schema_version"] == 2
    response = _layout_snapshot_response(definition_id, 1, 1, snapshot)
    response["schema_version"] = response_schema
    layout = response["layout"]
    assert isinstance(layout, dict)
    layout["schema_version"] = layout_schema

    client.succeed(save_call, 200, response)

    assert widget.layout_preview_dirty
    assert adapter.dialog.editor.layout_refresh_required
    assert widget.saved_layout_revision == 0


def test_layout_get_rejects_definition_identity_mismatch(
    managed_controller: Any,
) -> None:
    _window, client, adapter = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000080"
    _load_one_definition(client, adapter, definition_id=definition_id, revision=1)
    layout_call = client.calls[-1]
    client.succeed(
        layout_call,
        200,
        _layout("00000000-0000-4000-8000-000000000081", 1, layout_revision=1),
    )

    assert adapter.dialog.graph_widget._saved_layout_definition_id is None
    assert adapter.dialog.status_label.text() == tr(
        "Saved layout is unavailable; the current preview is unchanged"
    )


def test_definitions_controller_manual_paging_deduplicates_and_loads_exact_detail(
    managed_controller: Any,
) -> None:
    window, client, controller = managed_controller()
    first_id = "00000000-0000-4000-8000-000000000001"
    second_id = "00000000-0000-4000-8000-000000000002"
    first = client.calls[-1]
    assert first[0] == "list"
    assert not hasattr(controller, "timer")
    client.succeed(first, 200, {"definitions": [_summary(first_id)], "next_cursor": "v1:next"})
    detail = client.calls[-1]
    client.succeed(detail, 200, _detail(first_id, 2))

    controller.dialog.load_more_button.click()
    page = client.calls[-1]
    assert page[0] == "list"
    assert page[3] == {"cursor": "v1:next", "limit": 50}
    client.succeed(
        page,
        200,
        {"definitions": [_summary(first_id, 4), _summary(second_id, 1)], "next_cursor": None},
    )

    assert controller.dialog.definition_list.count() == 2
    assert controller.dialog.current_definition_id == first_id
    assert controller.dialog.latest_revision == 4
    assert controller.controller._definition_rows[first_id]["latest_revision"] == 4
    assert controller.is_open
    assert window._ready


def test_controller_accepts_unverified_summary_then_marks_latest_detail(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000008"
    client.succeed(
        client.calls[-1],
        200,
        {
            "definitions": [
                {
                    "definition_id": definition_id,
                    "latest_revision": 2,
                    "document_name": "Fast list name",
                    "created_at": "2026-12-01T00:00:00+00:00",
                    "updated_at": "2026-12-02T00:00:00+00:00",
                    "verification_status": "unverified",
                }
            ],
            "next_cursor": None,
        },
    )
    row_item = controller.dialog._item_for_definition(definition_id)
    assert row_item is not None and "Summary not freshly verified" in row_item.text()
    detail_call = client.calls[-1]
    detail = _detail(definition_id, 2)
    detail["document_name"] = "Verified latest name"
    client.succeed(detail_call, 200, detail)

    row_item = controller.dialog._item_for_definition(definition_id)
    assert (
        controller.controller._definition_rows[definition_id]["verification_status"]
        == "revision_verified"
    )
    assert row_item is not None and "Verified latest name" in row_item.text()
    assert row_item is not None and "Latest revision verified" in row_item.text()


def test_definitions_controller_create_unknown_retries_same_frozen_body_then_reloads(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, {"definitions": [], "next_cursor": None})
    controller.dialog.new_button.click()
    source = "document:\n  name: exact saved text\n"
    controller.dialog.yaml_editor.setPlainText(source)
    controller.dialog.contract_checkbox.setChecked(True)
    controller.dialog.contract_editor.setPlainText('{"future_contract_field":"keep"}')
    controller.dialog.create_button.click()
    first = client.calls[-1]
    assert first[0] == "create"
    first_payload = first[3]
    assert isinstance(first_payload, dict)
    assert first_payload["source_yaml"] == source
    assert first_payload["contract"] == {"future_contract_field": "keep"}
    mutation_id = first_payload["mutation_request_id"]
    assert isinstance(mutation_id, str)
    assert str(UUID(mutation_id)) == mutation_id

    client.fail(first, 0, "timeout")
    assert controller.dialog.retry_button.isVisible()
    controller.dialog.retry_button.click()
    retry = client.calls[-1]
    assert retry[0] == "create"
    assert retry[3] == first_payload

    created_id = "00000000-0000-4000-8000-000000000003"
    created_etag = '"workflow-definition-v2-' + "e" * 64 + '"'
    client.succeed(
        retry,
        201,
        {
            "definition_id": created_id,
            "revision": 1,
            "etag": created_etag,
        },
    )
    detail_call = client.calls[-1]
    assert detail_call[0] == "detail"
    assert detail_call[3] == (created_id, 1)
    saved_detail = _detail(created_id, 1, source)
    saved_detail["document_name"] = "exact saved text"
    saved_detail["etag"] = created_etag
    client.succeed(detail_call, 200, saved_detail)
    assert controller.dialog.current_definition_id == created_id
    saved_row = controller.controller._definition_rows[created_id]
    assert saved_row["document_name"] == "exact saved text"
    item = controller.dialog._item_for_definition(created_id)
    assert item is not None and "exact saved text" in item.text()
    assert len([call for call in client.calls if call[0] == "list"]) == 1
    assert len([call for call in client.calls if call[0] == "create"]) == 2


def test_definitions_controller_update_unknown_retries_same_mutation_then_reloads(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000063"
    _load_one_definition(client, controller, definition_id=definition_id, revision=2)
    source = "document:\n  name: updated isolated revision\n"
    controller.dialog.yaml_editor.setPlainText(source)
    controller.dialog.save_revision_button.click()
    first = client.calls[-1]
    assert first[0] == "update"
    first_payload = first[3][1]
    first_etag = first[3][2]
    assert isinstance(first_payload, dict)
    mutation_id = first_payload["mutation_request_id"]

    client.fail(first, 0, "timeout")
    assert controller.dialog.retry_button.isVisible()
    controller.dialog.retry_button.click()
    retry = client.calls[-1]
    assert retry[0] == "update"
    assert retry[3][1] == first_payload
    assert retry[3][2] == first_etag
    assert retry[3][1]["mutation_request_id"] == mutation_id

    updated_etag = '"workflow-definition-v2-' + "e" * 64 + '"'
    client.succeed(
        retry,
        200,
        {"definition_id": definition_id, "revision": 3, "etag": updated_etag},
    )
    detail = client.calls[-1]
    assert detail[0] == "detail"
    assert detail[3] == (definition_id, 3)
    saved_detail = _detail(definition_id, 3, source)
    saved_detail["etag"] = updated_etag
    client.succeed(detail, 200, saved_detail)

    assert controller.dialog.current_definition_id == definition_id
    assert controller.dialog.selected_revision == 3
    assert controller.dialog.latest_revision == 3
    assert controller.dialog.yaml_editor.toPlainText() == source
    assert not controller.dialog.mutation_locked
    assert len([call for call in client.calls if call[0] == "update"]) == 2


def test_definitions_controller_accepts_noop_update_ack_for_current_revision(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000064"
    source = "document:\n  name: Recipe\n"
    _load_one_definition(client, controller, definition_id=definition_id, revision=2, source=source)

    controller.dialog.save_revision_button.click()
    update = client.calls[-1]
    assert update[0] == "update"
    assert isinstance(update[3], tuple)
    assert update[3][0] == definition_id
    request_etag = update[3][2]

    client.succeed(
        update,
        200,
        {"definition_id": definition_id, "revision": 2, "etag": request_etag},
    )
    detail = client.calls[-1]
    assert detail[0] == "detail"
    assert detail[3] == (definition_id, 2)
    saved_detail = _detail(definition_id, 2, source)
    saved_detail["etag"] = request_etag
    client.succeed(detail, 200, saved_detail)

    layout = client.calls[-1]
    assert layout[0] == "layout"

    assert controller.dialog.current_definition_id == definition_id
    assert controller.dialog.selected_revision == 2
    assert controller.dialog.latest_revision == 2
    assert not controller.dialog.mutation_locked
    assert controller.dialog.status_label.text() == tr("Definition saved")


def test_historical_detail_does_not_replace_latest_list_name(managed_controller: Any) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000007"
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(definition_id, 3)], "next_cursor": None},
    )
    latest_detail = client.calls[-1]
    latest_payload = _detail(definition_id, 3)
    latest_payload["document_name"] = "Current name"
    client.succeed(latest_detail, 200, latest_payload)

    controller.dialog.revision_spin.setValue(2)
    historical_detail = client.calls[-1]
    assert historical_detail[0] == "detail"
    historical_payload = _detail(definition_id, 2)
    historical_payload["document_name"] = "Old name"
    client.succeed(historical_detail, 200, historical_payload)

    assert controller.dialog.selected_revision == 2
    assert controller.controller._definition_rows[definition_id]["document_name"] == "Current name"
    item = controller.dialog._item_for_definition(definition_id)
    assert item is not None and "Current name" in item.text()


def test_definitions_controller_update_conflict_keeps_draft_and_etag(
    managed_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000004"
    _load_one_definition(client, controller, definition_id=definition_id)
    edited = "document:\n  name: user draft\n"
    controller.dialog.yaml_editor.setPlainText(edited)
    controller.dialog.save_revision_button.click()
    update = client.calls[-1]
    assert update[0] == "update"
    assert update[3][0] == definition_id
    assert update[3][2] == '"workflow-definition-v2-' + "d" * 64 + '"'

    client.fail(update, 412, "precondition_failed")
    assert controller.dialog.yaml_editor.toPlainText() == edited
    assert controller.dialog.is_dirty
    assert not controller.dialog.mutation_locked
    assert "reload" in controller.dialog.status_label.text().lower()
    assert controller.dialog.latest_button.isEnabled()

    monkeypatch.setattr(controller.dialog, "confirm_discard", lambda _action: True)
    controller.dialog.latest_button.click()
    latest_call = client.calls[-1]
    assert latest_call[0] == "detail"
    assert latest_call[3] == (definition_id, None)
    client.succeed(latest_call, 200, _detail(definition_id, 3))
    assert controller.dialog.selected_revision == 3
    assert controller.dialog.latest_revision == 3


def test_definitions_controller_validation_result_is_stale_after_edit(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, {"definitions": [], "next_cursor": None})
    controller.dialog.new_button.click()
    controller.dialog.yaml_editor.setPlainText("document:\n  name: validate\n")
    controller.dialog.validate_button.click()
    validation = client.calls[-1]
    assert validation[0] == "validate"
    controller.dialog.yaml_editor.appendPlainText("# edited while validating")
    client.succeed(
        validation,
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 1,
        },
    )
    assert "stale" in controller.dialog.validation_label.text().lower()
    assert controller.dialog.status_label.text() == tr("Validation result is stale")


def test_sample_while_r2_validation_clears_loading_and_keeps_ready_run_enabled(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000061"
    source = "\n".join(
        (
            "document: {dsl: 1.0.3, namespace: codexbridge, name: Sample-While, version: 1.0.0}",
            "evaluate: {language: jq, mode: strict}",
            "do:",
            "  - initialize-iteration: {set: {value: 0}}",
            "  - while-loop:",
            "      metadata:",
            "        codexbridge-loop:",
            "          version: 1",
            "          mode: while",
            '          condition: "${ $cbvars.workflow.iteration < 3 }"',
            "          max_iterations: 3",
            "      do:",
            "        - increment-iteration: {set: {value: 1}}",
            "  - result: {set: {value: 1}}",
            "",
        )
    )
    _load_one_definition(client, controller, definition_id=definition_id, revision=2, source=source)

    dialog = controller.dialog
    assert dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == ""
    assert dialog.status_label.text() == tr("Saved revision loaded")

    dialog.validate_button.click()
    validation = client.calls[-1]
    assert validation[0] == "validate"
    assert dialog.status_label.text() == tr("Validating saved definition…")
    assert not dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == tr(
        "Wait for definition validation to finish"
    )
    client.succeed(
        validation,
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 2,
        },
    )

    assert dialog.status_label.text() == tr("Definition validation succeeded")
    assert dialog.run_saved_revision_button.isEnabled()
    assert dialog.run_saved_revision_button.toolTip() == ""
    assert not any(call[0] == "saved_start" for call in client.calls)


def test_late_validation_response_does_not_replace_new_detail_status(
    managed_controller: Any,
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000063"
    _load_one_definition(client, controller, definition_id=definition_id, revision=2)

    controller.dialog.validate_button.click()
    validation = client.calls[-1]
    assert validation[0] == "validate"
    controller.dialog.reload_button.click()
    detail = client.calls[-1]
    assert detail[0] == "detail"
    assert controller.dialog.status_label.text() == tr("Loading saved revision…")

    client.succeed(
        validation,
        200,
        {
            "valid": True,
            "source_sha256": "a" * 64,
            "canonical_sha256": "b" * 64,
            "max_live_codex_jobs": 2,
        },
    )
    assert controller.dialog.status_label.text() == tr("Loading saved revision…")

    client.succeed(detail, 200, _detail(definition_id, 2))
    assert controller.dialog.status_label.text() == tr("Saved revision loaded")
    assert controller.dialog.run_saved_revision_button.isEnabled()


def test_definitions_controller_token_change_does_not_retry_mutation_and_close_aborts_reads(
    managed_controller: Any,
) -> None:
    window, client, controller = managed_controller()
    client.succeed(client.calls[-1], 200, {"definitions": [], "next_cursor": None})
    controller.dialog.new_button.click()
    controller.dialog.yaml_editor.setPlainText("document:\n  name: pending\n")
    controller.dialog.create_button.click()
    mutation = client.calls[-1]
    window._control_token = "token-two"
    controller.notify_readiness_changed()
    assert len([call for call in client.calls if call[0] == "create"]) == 1
    assert controller.dialog.retry_button.isVisible()

    controller.dialog.force_close()
    assert controller.is_open is False
    assert mutation[1] in client.aborted
    controller.open()
    assert controller.dialog._force_close is False
    controller.dialog.force_close()


def _open_saved_run_dialog(
    client: FakeDefinitionClient,
    controller: WorkflowDefinitionsV1Adapter,
    *,
    definition_id: str = "00000000-0000-4000-8000-000000000001",
    latest_revision: int = 3,
    selected_revision: int = 2,
) -> None:
    client.succeed(
        client.calls[-1],
        200,
        {"definitions": [_summary(definition_id, latest_revision)], "next_cursor": None},
    )
    detail_call = client.calls[-1]
    client.succeed(detail_call, 200, _detail(definition_id, latest_revision))
    controller.dialog.revision_spin.setValue(selected_revision)
    revision_call = client.calls[-1]
    assert revision_call[0] == "detail"
    assert revision_call[3] == (definition_id, selected_revision)
    client.succeed(
        revision_call,
        200,
        _detail(
            definition_id,
            selected_revision,
            contract={
                "input_schema": {
                    "type": "object",
                    "properties": {"x": {"type": "integer"}},
                }
            },
        ),
    )
    assert controller.dialog.run_saved_revision_button.isEnabled()
    controller.dialog.run_saved_revision_button.click()
    assert controller._saved_run_dialog is not None


def test_definitions_controller_runs_the_selected_historical_revision_and_emits_workflow(
    managed_controller: Any, tmp_path: Any
) -> None:
    _window, client, controller = managed_controller()
    definition_id = "00000000-0000-4000-8000-000000000005"
    _open_saved_run_dialog(client, controller, definition_id=definition_id)
    run_dialog = controller._saved_run_dialog
    assert run_dialog is not None
    assert run_dialog.definition.revision == 2
    assert run_dialog.contract_schema_view.toPlainText().startswith("{")
    run_dialog.workspace_edit.setText(str(tmp_path))
    run_dialog.input_editor.setPlainText('{"x": 7}')
    default_payload, default_error = run_dialog.collect_input()
    assert default_error is None
    assert default_payload is not None and "debug" not in default_payload
    run_dialog.debug_enabled.setChecked(True)
    run_dialog.initial_breakpoints_editor.setPlainText(
        '[{"node_pointer":"/do/0/agent","scope":"do"}]'
    )

    accepted: list[str] = []
    controller.saved_run_accepted.connect(accepted.append)
    run_dialog.start_button.click()
    call = client.calls[-1]
    assert call[0] == "saved_start"
    assert call[2] == "token-one"
    sent_id, sent_payload = call[3]
    assert sent_id == definition_id
    assert sent_payload == {
        "client_request_id": sent_payload["client_request_id"],
        "revision": 2,
        "workspace_root": str(tmp_path.resolve()),
        "input": {"x": 7},
        "debug": {
            "enabled": True,
            "initial_breakpoints": [
                {"node_pointer": "/do/0/agent", "scope": "do", "enabled": True}
            ],
        },
    }
    assert set(sent_payload) == {
        "client_request_id",
        "revision",
        "workspace_root",
        "input",
        "debug",
    }
    assert str(UUID(sent_payload["client_request_id"])) == sent_payload["client_request_id"]

    client.succeed(
        call,
        202,
        {
            "definition_id": definition_id,
            "revision": 2,
            "workflow_id": "00000000-0000-4000-8000-000000000006",
            "run_id": "run-" + "f" * 32,
            "status": "starting",
        },
    )
    assert accepted == ["00000000-0000-4000-8000-000000000006"]
    assert controller.has_pending_saved_run is False


def test_definitions_controller_retries_unknown_saved_start_with_frozen_request_after_token_change(
    managed_controller: Any, tmp_path: Any
) -> None:
    window, client, controller = managed_controller()
    _open_saved_run_dialog(client, controller)
    run_dialog = controller._saved_run_dialog
    assert run_dialog is not None
    run_dialog.workspace_edit.setText(str(tmp_path))
    run_dialog.input_editor.setPlainText('{"seed": 1}')
    run_dialog.start_button.click()
    first = client.calls[-1]
    first_payload = first[3][1]
    client.fail(first, 0, "timeout")
    assert controller.has_pending_saved_run
    assert run_dialog.retry_button.isVisible()

    window._control_token = "token-two"
    controller.notify_readiness_changed()
    run_dialog.retry_button.click()
    retry = client.calls[-1]
    assert retry[0] == "saved_start"
    assert retry[2] == "token-two"
    assert retry[3] == first[3]
    assert retry[3][1] == first_payload


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (409, "workflow_needs_reconciliation"),
        (503, "workflow_worker_not_ready"),
        (500, "http_error"),
    ],
)
def test_definitions_controller_keeps_unknown_saved_run_outcome_for_same_request_retry(
    managed_controller: Any, tmp_path: Any, status: int, code: str
) -> None:
    _window, client, controller = managed_controller()
    _open_saved_run_dialog(client, controller)
    run_dialog = controller._saved_run_dialog
    assert run_dialog is not None
    run_dialog.workspace_edit.setText(str(tmp_path))
    run_dialog.start_button.click()
    original = client.calls[-1]
    client.fail(original, status, code)
    assert controller.has_pending_saved_run
    assert run_dialog.retry_button.isVisible()
    assert run_dialog.start_button.isEnabled() is False

    run_dialog.retry_button.click()
    retry = client.calls[-1]
    assert retry[0] == "saved_start"
    assert retry[3] == original[3]


def test_definitions_controller_definite_validation_failure_allows_corrected_new_request(
    managed_controller: Any, tmp_path: Any
) -> None:
    _window, client, controller = managed_controller()
    _open_saved_run_dialog(client, controller)
    run_dialog = controller._saved_run_dialog
    assert run_dialog is not None
    run_dialog.workspace_edit.setText(str(tmp_path))
    run_dialog.start_button.click()
    first = client.calls[-1]
    client.fail(first, 400, "workflow_input_invalid")
    assert not controller.has_pending_saved_run
    assert run_dialog.input_editor.isReadOnly() is False

    run_dialog.input_editor.setPlainText('{"corrected": true}')
    run_dialog.start_button.click()
    second = client.calls[-1]
    assert second[0] == "saved_start"
    assert second[3][1]["client_request_id"] != first[3][1]["client_request_id"]
    assert second[3][1]["input"] == {"corrected": True}


def test_definitions_controller_mismatched_accepted_response_remains_unknown(
    managed_controller: Any, tmp_path: Any
) -> None:
    _window, client, controller = managed_controller()
    _open_saved_run_dialog(client, controller)
    run_dialog = controller._saved_run_dialog
    assert run_dialog is not None
    run_dialog.workspace_edit.setText(str(tmp_path))
    run_dialog.start_button.click()
    call = client.calls[-1]
    client.succeed(
        call,
        202,
        {
            "definition_id": call[3][0],
            "revision": 3,
            "workflow_id": "00000000-0000-4000-8000-000000000006",
            "run_id": "run-" + "f" * 32,
            "status": "starting",
        },
    )
    assert controller.has_pending_saved_run
    assert run_dialog.retry_button.isVisible()


def test_definitions_controller_preserves_inflight_saved_run_when_normally_closed(
    managed_controller: Any, tmp_path: Any
) -> None:
    _window, client, controller = managed_controller()
    _open_saved_run_dialog(client, controller)
    run_dialog = controller._saved_run_dialog
    assert run_dialog is not None
    run_dialog.workspace_edit.setText(str(tmp_path))
    run_dialog.start_button.click()
    call = client.calls[-1]

    controller.close()

    assert controller.is_open
    assert run_dialog.isVisible()
    assert call[1] not in client.aborted


def test_definitions_controller_requires_explicit_confirmation_to_discard_unknown_saved_run(
    managed_controller: Any,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _window, client, controller = managed_controller()
    _open_saved_run_dialog(client, controller)
    run_dialog = controller._saved_run_dialog
    assert run_dialog is not None
    run_dialog.workspace_edit.setText(str(tmp_path))
    run_dialog.start_button.click()
    call = client.calls[-1]
    client.fail(call, 0, "timeout")
    assert controller.has_pending_saved_run
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.No,
    )
    run_dialog.close_button.click()
    assert controller.has_pending_saved_run
    assert run_dialog.isVisible()

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    run_dialog.close_button.click()
    assert not controller.has_pending_saved_run
    assert controller._saved_run_dialog is None
