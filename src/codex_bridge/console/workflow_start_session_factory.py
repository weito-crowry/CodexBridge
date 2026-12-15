from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtWidgets import QWidget

from .workflow_controller import WorkflowStartSession, WorkflowStartSessionFactory
from .workflows_dialog import StartWorkflowDialog


class WorkflowStartDialogSessionFactory(WorkflowStartSessionFactory):
    def __init__(self, parent: QWidget, *, modal: bool = True) -> None:
        self._parent = parent
        self._modal = modal

    def open(
        self,
        allowed_roots: Sequence[str],
        on_submit: Callable[[str, object], None],
        on_closed: Callable[[WorkflowStartSession], None],
    ) -> WorkflowStartSession:
        dialog = StartWorkflowDialog(allowed_roots, self._parent)
        dialog.setModal(self._modal)
        dialog.submitted.connect(on_submit)
        dialog.finished.connect(lambda _result, dialog=dialog: self._finish(dialog, on_closed))
        dialog.show()
        return dialog

    @staticmethod
    def _finish(
        dialog: StartWorkflowDialog,
        on_closed: Callable[[WorkflowStartSession], None],
    ) -> None:
        on_closed(dialog)
        dialog.deleteLater()
