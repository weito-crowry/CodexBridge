from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QActionGroup, QKeySequence
from PySide6.QtWidgets import QMenuBar, QToolBar, QVBoxLayout, QWidget

from ..i18n import tr


class WorkflowCommandSurface(QWidget):
    """Standard Workflow menus and a compact toolbar over shared actions."""

    def __init__(self, owner: QWidget) -> None:
        super().__init__(owner)
        self.setObjectName("v2WorkflowCommandSurface")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        self.menu_bar = QMenuBar(self)
        self.menu_bar.setObjectName("v2WorkflowMenuBar")
        self.menu_bar.setNativeMenuBar(False)
        layout.addWidget(self.menu_bar)

        self.toolbar = QToolBar(tr("Workflow commands"), self)
        self.toolbar.setObjectName("v2WorkflowCommonToolbar")
        self.toolbar.setMovable(False)
        self.toolbar.setFloatable(False)
        self.toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.toolbar.setMaximumHeight(28)
        layout.addWidget(self.toolbar)

        self.command_actions: dict[str, QAction] = {}
        self._owner = owner
        self._create_actions()
        self._build_menus()
        self._build_toolbar()

    def _create_action(
        self,
        name: str,
        label: str,
        *,
        checkable: bool = False,
        shortcut: QKeySequence.StandardKey | None = None,
    ) -> QAction:
        action = QAction(tr(label), self._owner)
        action.setObjectName(f"v2Workflow{name.title().replace('_', '')}Action")
        action.setCheckable(checkable)
        if shortcut is not None:
            action.setShortcut(QKeySequence(shortcut))
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.command_actions[name] = action
        return action

    def _create_actions(self) -> None:
        self._create_action(
            "new_definition", "New definition", shortcut=QKeySequence.StandardKey.New
        )
        self._create_action("save_definition", "Save", shortcut=QKeySequence.StandardKey.Save)
        self._create_action("save_metadata", "Save title and project")
        self._create_action("reload_definition", "Reload / Discard")
        self._create_action("undo_layout", "Undo layout")
        self._create_action("redo_layout", "Redo layout")
        self._create_action("edit_graph", "Edit graph", checkable=True)
        self._create_action("select_mode", "Select", checkable=True)
        self._create_action("pan_mode", "Hand", checkable=True)
        self._create_action("scroll_mode", "Scroll", checkable=True)
        self._create_action("add_node", "Add node")
        self._create_action("latest_revision", "Latest")
        self._create_action("validate", "Validate")
        self._create_action("run_saved_revision", "Run saved revision")
        self._create_action("refresh", "Refresh")
        self._create_action("show_history", "Show run history", checkable=True)
        self._create_action("show_definition_details", "Show definition details", checkable=True)
        self._create_action("show_run_details", "Show run details", checkable=True)

        self.navigation_mode_group = QActionGroup(self._owner)
        self.navigation_mode_group.setExclusive(True)
        for name in ("select_mode", "pan_mode", "scroll_mode"):
            self.navigation_mode_group.addAction(self.command_actions[name])

    def _build_menus(self) -> None:
        file_menu = self.menu_bar.addMenu(tr("File"))
        file_menu.setObjectName("v2WorkflowFileMenu")
        for name in ("new_definition", "save_definition", "save_metadata", "reload_definition"):
            file_menu.addAction(self.command_actions[name])

        edit_menu = self.menu_bar.addMenu(tr("Edit"))
        edit_menu.setObjectName("v2WorkflowEditMenu")
        for name in ("undo_layout", "redo_layout"):
            edit_menu.addAction(self.command_actions[name])
        edit_menu.addSeparator()
        for name in ("edit_graph", "select_mode", "pan_mode", "scroll_mode"):
            edit_menu.addAction(self.command_actions[name])

        workflow_menu = self.menu_bar.addMenu(tr("Workflow"))
        workflow_menu.setObjectName("v2WorkflowWorkflowMenu")
        for name in (
            "latest_revision",
            "add_node",
            "validate",
            "run_saved_revision",
            "refresh",
        ):
            workflow_menu.addAction(self.command_actions[name])

        view_menu = self.menu_bar.addMenu(tr("View"))
        view_menu.setObjectName("v2WorkflowViewMenu")
        for name in (
            "show_history",
            "show_definition_details",
            "show_run_details",
        ):
            view_menu.addAction(self.command_actions[name])

    def _build_toolbar(self) -> None:
        for name in ("save_definition", "undo_layout", "redo_layout"):
            self.toolbar.addAction(self.command_actions[name])
        self.toolbar.addSeparator()
        for name in (
            "edit_graph",
            "select_mode",
            "pan_mode",
            "add_node",
            "validate",
            "run_saved_revision",
        ):
            self.toolbar.addAction(self.command_actions[name])
        self.toolbar.addSeparator()
        self.toolbar.addAction(self.command_actions["refresh"])
