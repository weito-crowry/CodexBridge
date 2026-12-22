from __future__ import annotations

from collections.abc import Iterable
from math import isfinite
from typing import Literal

from PySide6.QtCore import QPoint, QRectF, QSettings, Qt, Signal
from PySide6.QtGui import QKeyEvent, QMouseEvent, QResizeEvent, QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QGraphicsItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QToolButton,
    QWidget,
)

from .i18n import tr

WorkflowGraphNavigationMode = Literal["select", "hand", "scroll"]
WORKFLOW_GRAPH_NAVIGATION_MODE_KEY = "workflow/graph/navigation_mode"
_NAVIGATION_MODES: tuple[WorkflowGraphNavigationMode, ...] = ("select", "hand", "scroll")
_MODE_LABELS: tuple[tuple[WorkflowGraphNavigationMode, str], ...] = (
    ("select", "Select"),
    ("hand", "Hand"),
    ("scroll", "Scroll"),
)


class WorkflowGraphNavigationView(QGraphicsView):
    """Shared view navigation while leaving graph-specific selection to each widget."""

    zoom_changed = Signal(float)
    selection_availability_changed = Signal(bool)

    def __init__(
        self,
        scene: QGraphicsScene,
        parent: QWidget | None = None,
        *,
        minimum_zoom: float,
        maximum_zoom: float,
        auto_fit_on_resize: bool = False,
    ) -> None:
        super().__init__(scene, parent)
        self._minimum_zoom = minimum_zoom
        self._maximum_zoom = maximum_zoom
        self._auto_fit_on_resize = auto_fit_on_resize
        self._navigation_mode: WorkflowGraphNavigationMode = "select"
        self._user_adjusted_view = False
        self._space_pressed = False
        self._pan_button: Qt.MouseButton | None = None
        self._pan_start: QPoint | None = None
        self._pan_anchor: QPoint | None = None
        self._pan_dragged = False
        self._left_press_position: QPoint | None = None
        self._left_dragged = False
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    @property
    def navigation_mode(self) -> WorkflowGraphNavigationMode:
        return self._navigation_mode

    @property
    def zoom_level(self) -> float:
        return self.transform().m11()

    def set_navigation_mode(self, mode: WorkflowGraphNavigationMode) -> None:
        if mode not in _NAVIGATION_MODES:
            mode = "select"
        if mode == self._navigation_mode:
            self._update_cursor()
            return
        self._navigation_mode = mode
        self._update_cursor()

    def selection_bounds(self) -> QRectF | None:
        return None

    def handle_selection_click(self, position: QPoint) -> None:
        del position

    def clear_selected_edge(self) -> bool:
        return False

    def refresh_selection_availability(self) -> None:
        self.selection_availability_changed.emit(self.selection_bounds() is not None)

    def zoom_by(self, factor: float, anchor_position: QPoint | None = None) -> None:
        if not isfinite(factor) or factor <= 0.0:
            return
        self.zoom_to(self.zoom_level * factor, anchor_position)

    def zoom_to(self, zoom_level: float, anchor_position: QPoint | None = None) -> None:
        if not isfinite(zoom_level):
            return
        target = min(self._maximum_zoom, max(self._minimum_zoom, zoom_level))
        current = self.zoom_level
        if abs(target - current) < 1e-9:
            return
        anchor = self.viewport().rect().center() if anchor_position is None else anchor_position
        scene_anchor = self.mapToScene(anchor)
        factor = target / current
        self.scale(factor, factor)
        mapped_anchor = self.mapFromScene(scene_anchor)
        self.horizontalScrollBar().setValue(
            self.horizontalScrollBar().value() + mapped_anchor.x() - anchor.x()
        )
        self.verticalScrollBar().setValue(
            self.verticalScrollBar().value() + mapped_anchor.y() - anchor.y()
        )
        self._user_adjusted_view = True
        self.sync_zoom_state()

    def reset_zoom(self) -> None:
        self.zoom_to(1.0)

    def reset_transform_to(self, zoom_level: float, *, user_adjusted: bool) -> None:
        target = min(self._maximum_zoom, max(self._minimum_zoom, zoom_level))
        self.resetTransform()
        self.scale(target, target)
        self._user_adjusted_view = user_adjusted
        self.sync_zoom_state()

    def sync_zoom_state(self) -> None:
        self.zoom_changed.emit(self.zoom_level)

    def fit_graph(self) -> None:
        self.fit_all()

    def fit_all(self) -> None:
        scene = self.scene()
        if scene is None:
            return
        bounds = scene.itemsBoundingRect()
        if bounds.isEmpty():
            bounds = self.sceneRect()
        self.fit_bounds(bounds, user_adjusted=False)

    def fit_selection(self) -> bool:
        bounds = self.selection_bounds()
        if bounds is None:
            return False
        self.fit_bounds(bounds, user_adjusted=True)
        return True

    def fit_bounds(self, bounds: QRectF, *, user_adjusted: bool) -> None:
        if bounds.isEmpty():
            return
        padded = bounds.adjusted(-28.0, -28.0, 28.0, 28.0)
        available_width = max(1.0, float(self.viewport().width() - 24))
        available_height = max(1.0, float(self.viewport().height() - 24))
        target = min(
            available_width / max(1.0, padded.width()),
            available_height / max(1.0, padded.height()),
        )
        self.reset_transform_to(target, user_adjusted=user_adjusted)
        self.centerOn(padded.center())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        scene = self.scene()
        if (
            self._auto_fit_on_resize
            and not self._user_adjusted_view
            and scene is not None
            and not scene.itemsBoundingRect().isEmpty()
        ):
            self.fit_graph()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        pixel_delta = event.pixelDelta().y()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if delta:
                factor = 1.15 ** (delta / 120.0)
            elif pixel_delta:
                factor = 1.0015**pixel_delta
            else:
                event.ignore()
                return
            self.zoom_by(factor, event.position().toPoint())
            event.accept()
            return
        if self._navigation_mode == "scroll":
            shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if shift:
                amount = event.pixelDelta().x() or pixel_delta
                if not amount:
                    amount = round(delta / 120.0 * self.horizontalScrollBar().singleStep() * 3)
                bar = self.horizontalScrollBar()
            else:
                amount = pixel_delta
                if not amount:
                    amount = round(delta / 120.0 * self.verticalScrollBar().singleStep() * 3)
                bar = self.verticalScrollBar()
            if amount:
                bar.setValue(bar.value() - amount)
                self._user_adjusted_view = True
                event.accept()
            else:
                event.ignore()
            return
        if delta:
            self.zoom_by(1.15 ** (delta / 120.0), event.position().toPoint())
        elif pixel_delta:
            self.zoom_by(1.0015**pixel_delta, event.position().toPoint())
        else:
            event.ignore()
            return
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        button = event.button()
        should_pan = button == Qt.MouseButton.MiddleButton or (
            button == Qt.MouseButton.LeftButton
            and (self._navigation_mode == "hand" or self._space_pressed)
        )
        if should_pan:
            position = event.position().toPoint()
            self._pan_button = button
            self._pan_start = position
            self._pan_anchor = position
            self._pan_dragged = False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if button == Qt.MouseButton.LeftButton:
            self._left_press_position = event.position().toPoint()
            self._left_dragged = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._pan_button is not None and self._pan_anchor is not None:
            position = event.position().toPoint()
            if not self._pan_dragged:
                start = self._pan_start or self._pan_anchor
                if (position - start).manhattanLength() <= QApplication.startDragDistance():
                    event.accept()
                    return
                self._pan_dragged = True
                delta = position - start
            else:
                delta = position - self._pan_anchor
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            self._pan_anchor = position
            self._user_adjusted_view = True
            event.accept()
            return
        if (
            self._left_press_position is not None
            and (event.position().toPoint() - self._left_press_position).manhattanLength()
            > QApplication.startDragDistance()
        ):
            self._left_dragged = True
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._pan_button is not None and event.button() == self._pan_button:
            self._pan_button = None
            self._pan_start = None
            self._pan_anchor = None
            self._pan_dragged = False
            self._update_cursor()
            event.accept()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        position = event.position().toPoint()
        was_click = (
            self._left_press_position is not None
            and not self._left_dragged
            and (position - self._left_press_position).manhattanLength()
            <= QApplication.startDragDistance()
        )
        self._left_press_position = None
        self._left_dragged = False
        super().mouseReleaseEvent(event)
        if was_click and self._navigation_mode in {"select", "scroll"}:
            self.handle_selection_click(position)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_pressed = True
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and self.clear_selected_edge():
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_pressed = False
            event.accept()
            return
        super().keyReleaseEvent(event)

    def _update_cursor(self) -> None:
        if self._pan_button is not None:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif self._navigation_mode == "hand":
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.unsetCursor()


class WorkflowGraphNavigationToolbar(QWidget):
    """Mode, zoom, and fit controls shared by definition and execution graphs."""

    def __init__(
        self,
        view: WorkflowGraphNavigationView,
        parent: QWidget | None = None,
        *,
        settings: QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self.view = view
        self.settings = settings if settings is not None else QSettings("CodexBridge", "Console")
        self.settings_key = WORKFLOW_GRAPH_NAVIGATION_MODE_KEY
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)

        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self.mode_buttons: dict[WorkflowGraphNavigationMode, QToolButton] = {}
        for mode, label in _MODE_LABELS:
            button = QToolButton(self)
            button.setObjectName(f"workflowGraph{mode.title()}ModeButton")
            button.setText(tr(label))
            button.setToolTip(tr(label))
            button.setAccessibleName(tr(label))
            button.setCheckable(True)
            self._mode_group.addButton(button)
            self.mode_buttons[mode] = button
            layout.addWidget(button)
            button.clicked.connect(
                lambda checked, current=mode: self._mode_clicked(current, checked)
            )

        separator = QFrame(self)
        separator.setFrameShape(QFrame.Shape.VLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(separator)

        self.zoom_out_button = self._tool_button("workflowGraphZoomOutButton", "Zoom out", "−")
        self.zoom_out_button.clicked.connect(lambda: self.view.zoom_by(1.0 / 1.15))
        layout.addWidget(self.zoom_out_button)
        self.zoom_label = QLabel("100%", self)
        self.zoom_label.setObjectName("workflowGraphZoomLabel")
        self.zoom_label.setMinimumWidth(46)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.zoom_label.setAccessibleName(tr("Zoom level"))
        layout.addWidget(self.zoom_label)
        self.zoom_in_button = self._tool_button("workflowGraphZoomInButton", "Zoom in", "+")
        self.zoom_in_button.clicked.connect(lambda: self.view.zoom_by(1.15))
        layout.addWidget(self.zoom_in_button)
        self.reset_zoom_button = self._tool_button(
            "workflowGraphZoomResetButton", "100%", tr("100%")
        )
        self.reset_zoom_button.clicked.connect(self.view.reset_zoom)
        layout.addWidget(self.reset_zoom_button)
        self.fit_all_button = self._tool_button("workflowGraphFitAllButton", "Fit all")
        self.fit_all_button.clicked.connect(self.view.fit_all)
        layout.addWidget(self.fit_all_button)
        self.fit_selection_button = self._tool_button(
            "workflowGraphFitSelectionButton", "Fit selection"
        )
        self.fit_selection_button.clicked.connect(self.view.fit_selection)
        self.fit_selection_button.setEnabled(False)
        layout.addWidget(self.fit_selection_button)
        layout.addStretch(1)

        saved_mode = self.settings.value(self.settings_key, "select")
        saved_navigation_mode: WorkflowGraphNavigationMode = (
            saved_mode
            if isinstance(saved_mode, str) and saved_mode in _NAVIGATION_MODES
            else "select"
        )
        self.mode_buttons[saved_navigation_mode].setChecked(True)
        self.view.set_navigation_mode(saved_navigation_mode)
        self.view.zoom_changed.connect(self._sync_zoom_label)
        self.view.selection_availability_changed.connect(self.fit_selection_button.setEnabled)
        self._sync_zoom_label(self.view.zoom_level)
        self.view.refresh_selection_availability()

    def _tool_button(self, object_name: str, label: str, text: str | None = None) -> QToolButton:
        button = QToolButton(self)
        button.setObjectName(object_name)
        button.setText(text if text is not None else tr(label))
        button.setToolTip(tr(label))
        button.setAccessibleName(tr(label))
        return button

    def _mode_clicked(self, mode: WorkflowGraphNavigationMode, checked: bool) -> None:
        if not checked:
            return
        self.view.set_navigation_mode(mode)
        self.settings.setValue(self.settings_key, mode)
        self.settings.sync()
        self.view.setFocus(Qt.FocusReason.OtherFocusReason)

    def _sync_zoom_label(self, zoom_level: float) -> None:
        self.zoom_label.setText(f"{zoom_level * 100:.0f}%")


def union_workflow_graph_item_bounds(items: Iterable[QGraphicsItem]) -> QRectF | None:
    """Return the scene bounds of visible selected graph items."""
    bounds: QRectF | None = None
    for item in items:
        if not isinstance(item, QGraphicsItem) or not item.isVisible():
            continue
        item_bounds = item.sceneBoundingRect()
        bounds = item_bounds if bounds is None else bounds.united(item_bounds)
    return bounds
