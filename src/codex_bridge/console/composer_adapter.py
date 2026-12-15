from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import QMessageBox, QTreeWidget, QTreeWidgetItem

from .composer_controller import (
    ComposerController,
    ComposerState,
    ControlContext,
    SelectionContext,
)
from .composer_widget import ComposerWidget
from .i18n import tr

if TYPE_CHECKING:
    from .api_client import ApiClient
    from .main_window import MainWindow


class ComposerWidgetBinding(QObject):
    """Connect a ComposerWidget to its state-owning controller."""

    def __init__(
        self,
        widget: ComposerWidget,
        controller: ComposerController,
        *,
        selection_signal: object | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent if parent is not None else widget)
        self.controller = controller
        self._widget = widget
        self._last_state: ComposerState | None = None

        widget.prompt_changed.connect(controller.update_prompt)
        widget.attachments_changed.connect(controller.update_attachments)
        widget.attachment_notice.connect(controller.report_attachment_notice)
        widget.send_requested.connect(controller.send)
        widget.stop_requested.connect(controller.stop)
        widget.new_thread_requested.connect(controller.start_new_thread_from_selection)
        widget.cwd_changed.connect(controller.change_cwd)
        widget.model_changed.connect(controller.select_model)
        widget.effort_changed.connect(controller.select_effort)
        widget.access_changed.connect(controller.select_access)
        connect_selection = getattr(selection_signal, "connect", None)
        if callable(connect_selection):
            connect_selection(controller.select_thread)
        controller.state_changed.connect(self._apply_state)
        self._apply_state(controller.state)

    def _apply_state(self, state: ComposerState) -> None:
        previous = self._last_state
        entering_new_draft = previous is None or previous.is_new_draft != state.is_new_draft
        if previous is None or previous.is_new_draft != state.is_new_draft:
            self._widget.set_draft_mode(state.is_new_draft)
        if previous is None or previous.target != state.target:
            self._widget.set_target(state.target)
        if previous is None or previous.prompt != state.prompt:
            self._widget.set_prompt_text(state.prompt)
        if self._widget.attachments != state.attachments:
            self._widget.set_attachments(state.attachments)

        cwd_inputs_changed = (
            previous is None
            or entering_new_draft
            or previous.allowed_cwds != state.allowed_cwds
            or previous.cwd != state.cwd
        )
        if cwd_inputs_changed and not self._cwd_options_match(state):
            self._widget.set_cwd_options(
                state.allowed_cwds,
                state.cwd if state.is_new_draft else None,
            )

        if state.is_new_draft:
            if not self._model_options_match(state):
                self._widget.set_model_options(
                    [(option.label, option.model_id) for option in state.model_options],
                    state.model,
                    available=state.capabilities_available,
                )
            if not self._effort_options_match(state):
                self._widget.set_effort_options(
                    [(effort, effort) for effort in state.effort_options],
                    state.effort,
                )
            if not self._access_options_match(state):
                self._widget.set_access(state.access)
        elif (
            entering_new_draft
            or previous is None
            or previous.readonly_metadata != state.readonly_metadata
        ):
            metadata = state.readonly_metadata
            self._widget.set_readonly_metadata(
                metadata.model,
                metadata.effort,
                metadata.access,
                model_tooltip=metadata.model_tooltip,
                effort_tooltip=metadata.effort_tooltip,
                access_tooltip=metadata.access_tooltip,
            )

        if (
            previous is None
            or previous.status != state.status
            or previous.status_is_error != state.status_is_error
        ):
            self._widget.set_status(state.status, error=state.status_is_error)
        if previous is None or previous.send_enabled != state.send_enabled:
            self._widget.set_send_enabled(state.send_enabled)
        if (
            previous is None
            or previous.stop_visible != state.stop_visible
            or previous.stop_enabled != state.stop_enabled
        ):
            self._widget.set_stop_state(
                visible=state.stop_visible,
                enabled=state.stop_enabled,
            )
        self._last_state = state

    def _cwd_options_match(self, state: ComposerState) -> bool:
        combo = self._widget.cwd_combo
        return combo.currentText() == (state.cwd or "")

    def _model_options_match(self, state: ComposerState) -> bool:
        combo = self._widget.model_combo
        expected_label = (
            tr("Model: Default")
            if state.capabilities_available
            else tr("Model: Default (catalog unavailable)")
        )
        actual = [(combo.itemData(index), combo.itemText(index)) for index in range(combo.count())]
        expected = [(None, expected_label)] + [
            (option.model_id, option.label) for option in state.model_options
        ]
        return actual == expected and self._widget.selected_model == state.model

    def _effort_options_match(self, state: ComposerState) -> bool:
        combo = self._widget.effort_combo
        actual = [(combo.itemData(index), combo.itemText(index)) for index in range(combo.count())]
        expected = [(None, tr("Effort: Default"))] + [
            (effort, effort) for effort in state.effort_options
        ]
        return actual == expected and self._widget.selected_effort == state.effort

    def _access_options_match(self, state: ComposerState) -> bool:
        combo = self._widget.access_combo
        actual = [(combo.itemData(index), combo.itemText(index)) for index in range(combo.count())]
        expected = [
            ("inherit", tr("Access: Default")),
            ("danger-full-access", tr("Access: Full Access")),
        ]
        return actual == expected and combo.currentData() == state.access


class V1ComposerAdapter(ComposerWidgetBinding):
    """Compatibility adapter for V1's MainWindow selection signal."""

    def __init__(
        self,
        window: MainWindow,
        widget: ComposerWidget,
        controller: ComposerController,
        *,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(
            widget,
            controller,
            selection_signal=window.thread_pane.thread_selected,
            parent=parent if parent is not None else window,
        )


def create_composer_widget_binding(
    widget: ComposerWidget,
    controller: ComposerController,
    *,
    parent: QObject | None = None,
) -> ComposerWidgetBinding:
    """Create a view binding without depending on either MainWindow version."""

    return ComposerWidgetBinding(widget, controller, parent=parent)


def create_composer_view_adapter(
    window: MainWindow,
    api_client: ApiClient,
    *,
    activity_is_current: Callable[[int, object], bool] | None = None,
    full_access_confirmation: Callable[[], bool] | None = None,
) -> V1ComposerAdapter:
    widget = cast(ComposerWidget, window.composer_widget)
    controller = ComposerController(
        api_client,
        allowed_roots=window._config.allowed_roots,
        selection_context=lambda: SelectionContext(
            window._selected_thread_id,
            window._selection_generation,
        ),
        control_context=lambda: ControlContext(
            window._bridge_control_allowed(),
            window._control_token,
            window._bridge_generation,
        ),
        thread_lookup=lambda thread_id: window.thread_pane._thread_for_id(thread_id),
        refresh_threads=window._request_threads,
        refresh_selected_status=window._request_selected_status,
        request_thread_selection=lambda thread_id: _request_thread_selection(window, thread_id),
        full_access_confirmation=(full_access_confirmation or (lambda: ask_full_access(widget))),
        activity_is_current=activity_is_current,
        parent=window,
    )
    return V1ComposerAdapter(window, widget, controller)


def ask_full_access(widget: ComposerWidget) -> bool:
    answer = QMessageBox.question(
        widget,
        tr("Confirm Full Access"),
        tr("Start this new thread with Full Access. Continue?"),
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


def _request_thread_selection(window: MainWindow, thread_id: str) -> bool:
    pane = window.thread_pane
    tree = pane.list_widget
    item = find_thread_item(tree, thread_id)
    if item is None:
        return False
    tree.setCurrentItem(item)
    pane.thread_selected.emit(thread_id)
    return True


def find_thread_item(tree: QTreeWidget, thread_id: str) -> QTreeWidgetItem | None:
    for index in range(tree.topLevelItemCount()):
        parent = tree.topLevelItem(index)
        if parent is None:
            continue
        for child_index in range(parent.childCount()):
            child = parent.child(child_index)
            if child is not None and child.data(0, Qt.ItemDataRole.UserRole) == thread_id:
                parent.setExpanded(True)
                return child
    return None
