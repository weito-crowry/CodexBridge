"""Interactive inspection of one saved run, separate from the workflow start session."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..workflows.contracts import canonical_json, parse_strict_json, sha256_json
from .i18n import tr

Json = dict[str, Any]
_PAGE = 50


class JsonTree(QTreeWidget):
    """Expand nested values only on demand."""

    def __init__(self) -> None:
        super().__init__()
        self.setHeaderLabels([tr("Key"), tr("Value")])
        self.setUniformRowHeights(True)
        self.setColumnWidth(0, 168)
        self._children: dict[int, Any] = {}
        self.itemExpanded.connect(self._expand)

    def display(self, value: Any, *, present: bool) -> None:
        self.clear()
        self._children.clear()
        if present:
            item = self._add(self.invisibleRootItem(), "$", value)
            item.setExpanded(True)

    def _add(self, parent: QTreeWidgetItem, name: str, value: Any) -> QTreeWidgetItem:
        container = isinstance(value, (list, dict))
        text = (
            (f"[{len(value)}]" if isinstance(value, list) else f"{{{len(value)}}}")
            if container
            else canonical_json(value)
        )
        item = QTreeWidgetItem(parent, [name, text])
        if container and value:
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
            self._children[id(item)] = value
        return item

    def _expand(self, item: QTreeWidgetItem) -> None:
        value = self._children.pop(id(item), None)
        if value is not None:
            for key, child in value.items() if isinstance(value, dict) else enumerate(value):
                self._add(item, str(key), child)


class WorkflowDebugPanel(QWidget):
    derived_run_started = Signal(object)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._client: Any = None
        self._ready: Callable[[], tuple[bool, str | None]] = lambda: (False, None)
        self._pending: tuple[str, str] | None = None
        self._target: Json = {}
        self._pointer: str | None = None
        self._vector: tuple[int, ...] | None = None
        self._offset = 0
        self._identity: Json = {}
        self._profile: Json | None = None
        self._data: Json = {}
        self._pin: str | None = None
        self._rows: list[Json] = []
        self._auto_variables = True
        self._recovering = False
        self._active = False
        self._checkpoint_unavailable = False
        self._preview_request: Json | None = None
        self._preview_digest: str | None = None
        self._preview_ready = False
        self._client_request_id: str | None = None
        self._start_requests: dict[str, Json] = {}
        self._unresolved_starts: dict[tuple[str, str], tuple[Json, Json]] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 4, 5, 4)
        self.status = QLabel(tr("Select a saved run."))
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.profile = QLineEdit("default")
        self.profile.setPlaceholderText(tr("Debug profile"))
        self.profile.setAccessibleName(tr("Debug profile"))
        self.revision = QLabel()
        reload = QPushButton(tr("Reload"))
        reload.clicked.connect(self.refresh)
        self.profile.returnPressed.connect(self.refresh)
        self.profile.textChanged.connect(self._profile_changed)
        self.rows = QComboBox()
        self.rows.setMinimumContentsLength(10)
        self.rows.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.rows.currentIndexChanged.connect(self._inspect)
        self.previous = QPushButton("‹")
        self.following = QPushButton("›")
        self.previous.setAccessibleName(tr("Previous page"))
        self.following.setAccessibleName(tr("Next page"))
        self.previous.clicked.connect(lambda: self._page(self._offset - _PAGE))
        self.following.clicked.connect(lambda: self._page(self._offset + _PAGE))
        self.phase = QComboBox()
        self.phase.addItems(["INPUT", "OUTPUT"])
        self.phase.currentIndexChanged.connect(self._render)
        self.origin = QLabel()
        self.origin.setTextFormat(Qt.TextFormat.PlainText)
        self.origin.setWordWrap(True)
        for controls in (
            (self.profile, self.revision, reload),
            (self.rows, self.previous, self.following),
            (self.phase, self.origin),
        ):
            row = QHBoxLayout()
            for widget in controls:
                row.addWidget(widget, 1 if widget in (self.rows, self.profile, self.origin) else 0)
            layout.addLayout(row)
        self.tabs = QTabWidget()
        self.tree = JsonTree()
        self.variables = JsonTree()
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText(tr("Edit JSON to save a fixed value."))
        self.tabs.addTab(self.tree, tr("Saved value"))
        self.tabs.addTab(self.variables, tr("Variables"))
        self.tabs.addTab(self.editor, tr("Fixed JSON"))
        layout.addWidget(self.tabs, 1)
        files = QHBoxLayout()
        for title, handler in (
            (tr("Import JSON"), self._load_file),
            (tr("Export JSON"), self._export),
        ):
            button = QPushButton(title)
            button.clicked.connect(handler)
            files.addWidget(button)
        layout.addLayout(files)
        actions = QHBoxLayout()
        self.use = QPushButton(tr("Use saved value"))
        self.use.clicked.connect(self._copy_saved)
        self.save = QPushButton(tr("Save pin"))
        self.save.clicked.connect(self._save)
        self.remove = QPushButton(tr("Unpin"))
        self.remove.clicked.connect(self._remove)
        for button in (self.use, self.save, self.remove):
            actions.addWidget(button)
        layout.addLayout(actions)
        execution = QHBoxLayout()
        self.mode = QComboBox(self)
        for mode in ("single", "to", "from", "resume"):
            self.mode.addItem(tr(mode.title()), mode)
        self.mode.setAccessibleName(tr("Partial execution mode"))
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.preview_button = QPushButton(tr("Preview execution"), self)
        self.preview_button.clicked.connect(self._preview_execution)
        self.reparse_button = QPushButton(tr("Reparse saved Agent"), self)
        self.reparse_button.clicked.connect(self._reparse_agent)
        self.start_button = QPushButton(tr("Start derived run"), self)
        self.start_button.clicked.connect(self._start_derived)
        execution.addWidget(self.mode)
        execution.addWidget(self.preview_button)
        execution.addWidget(self.reparse_button)
        execution.addWidget(self.start_button)
        layout.addLayout(execution)
        self.plan_summary = QPlainTextEdit(self)
        self.plan_summary.setObjectName("workflowExecutionPreview")
        self.plan_summary.setReadOnly(True)
        self.plan_summary.setMaximumHeight(130)
        self.plan_summary.setPlaceholderText(tr("Preview the selected execution range."))
        layout.addWidget(self.plan_summary)
        layout.addWidget(self.status)
        self._reset()

    def bind(self, client: Any, readiness: Callable[[], tuple[bool, str | None]]) -> None:
        self._client = client
        self._ready = readiness
        client.workflow_succeeded.connect(self._success)
        client.workflow_failed.connect(self._failed)

    def shutdown(self) -> None:
        self._active = False
        self._reset()
        if self._client is not None:
            for signal, handler in (
                (self._client.workflow_succeeded, self._success),
                (self._client.workflow_failed, self._failed),
            ):
                disconnect = getattr(signal, "disconnect", None)
                if callable(disconnect):
                    try:
                        disconnect(handler)
                    except (RuntimeError, TypeError):
                        pass
            self._client = None

    def activate(self, active: bool) -> None:
        self.setVisible(active)
        self._active = active
        if active:
            self.refresh()
        else:
            self._reset()

    def select(
        self,
        workflow_id: str | None,
        run_id: str | None,
        execution_id: str | None = None,
        pointer: str | None = None,
        vector: tuple[int, ...] | None = None,
    ) -> None:
        target = (
            {"workflow_id": workflow_id, "run_id": run_id, "execution_id": execution_id or run_id}
            if workflow_id and run_id
            else {}
        )
        if (target, pointer, vector) == (self._target, self._pointer, self._vector):
            return
        self._target, self._pointer, self._vector = target, pointer, vector
        self.refresh()

    def _reset(self) -> None:
        self._forget()
        self._checkpoint_unavailable = False
        self._invalidate_preview()
        self._identity = {}
        self._profile = None
        self._recovering = False
        self._rows = []
        self._data = {}
        self.revision.clear()
        with QSignalBlocker(self.rows):
            self.rows.clear()
        self.previous.setEnabled(False)
        self.following.setEnabled(False)
        self._update_action_states()
        self._render()

    def _forget(self) -> None:
        pending, self._pending = self._pending, None
        self.rows.setEnabled(True)
        if pending and pending[1] not in {"save", "start"}:
            self._client.abort_workflow_request(pending[0])

    def _profile_changed(self) -> None:
        self._invalidate_preview()
        self._reset()
        self.status.setText(tr("Reload to open this profile."))

    def _mode_changed(self) -> None:
        if self._pending and self._pending[1] == "preview":
            self._forget()
        self._invalidate_preview()

    def refresh(self) -> None:
        self._page(0)

    def _page(self, offset: int) -> None:
        self._reset()
        if not self._active or not self._target or not self.profile.text().strip():
            self.status.setText(tr("Select a saved run."))
            return
        self._offset = max(0, offset)
        self._request(
            "invocations",
            {
                **self._target,
                "node_pointer": self._pointer,
                "iteration_vector": list(self._vector) if self._vector is not None else None,
                "limit": _PAGE,
                "offset": self._offset,
            },
        )

    def _request(self, operation: str, payload: Json, *, start_context: Json | None = None) -> None:
        self._forget()
        ready, token = self._ready()
        send = getattr(self._client, "post_workflow_debug", None)
        if not ready or not token or not callable(send):
            self.status.setText(tr("Debug data is unavailable."))
            return
        key = "workflow-debug-" + uuid4().hex
        self._pending = (key, operation)
        if start_context is not None:
            self._start_requests[key] = {
                **start_context,
                "client_request_id": payload["client_request_id"],
            }
        if operation == "start":
            self._update_action_states()
        self.rows.setEnabled(operation != "save")
        self.status.setText(tr("Loading…"))
        self.save.setEnabled(False)
        self.remove.setEnabled(False)
        if not send(operation, token, payload, key=key) and self._pending == (key, operation):
            self._failed(key, 0, "request_failed")

    def _selected_invocation(self) -> Json | None:
        index = self.rows.currentIndex()
        return self._rows[index] if 0 <= index < len(self._rows) else None

    def _preview_unavailable_reason(self) -> str | None:
        profile = self._profile
        if not self._active or self._current_source_key() is None:
            return tr("Select a saved run.")
        if self._checkpoint_unavailable:
            return tr("This run has no execution checkpoint evidence.")
        if self._selected_invocation() is None:
            return tr("No recorded invocation is available for the selected node.")
        if (
            type(profile) is not dict
            or type(profile.get("revision")) is not int
            or profile["revision"] < 1
        ):
            return tr("Save a debug profile revision before previewing execution.")
        return None

    def _reparse_unavailable_reason(self) -> str | None:
        if not self._active or self._current_source_key() is None:
            return tr("Select a saved run.")
        if self._checkpoint_unavailable:
            return tr("This run has no execution checkpoint evidence.")
        if self._selected_invocation() is None:
            return tr("No recorded invocation is available for the selected node.")
        return None

    def _start_unavailable_reason(self) -> str | None:
        source = self._current_source_key()
        if not self._active or source is None:
            return tr("Select a saved run.")
        if self._start_in_flight(source):
            return tr("A derived run start is already in flight for this source run.")
        if source in self._unresolved_starts:
            return None
        if self._checkpoint_unavailable:
            return tr("This run has no execution checkpoint evidence.")
        if self._preview_request is not None and self._preview_digest and not self._preview_ready:
            return tr("Preview has unresolved items and cannot start.")
        if not self._preview_ready or self._preview_request is None or self._preview_digest is None:
            return tr("Preview a selected invocation before starting a derived run.")
        return None

    def _update_action_states(self) -> None:
        preview_reason = self._preview_unavailable_reason()
        reparse_reason = self._reparse_unavailable_reason()
        start_reason = self._start_unavailable_reason()
        for button, reason in (
            (self.preview_button, preview_reason),
            (self.reparse_button, reparse_reason),
            (self.start_button, start_reason),
        ):
            button.setEnabled(reason is None)
            button.setToolTip(reason or "")

    def _preview_execution(self) -> None:
        invocation = self._selected_invocation()
        profile = self._profile
        reason = self._preview_unavailable_reason()
        if reason is not None:
            self.status.setText(reason)
            return
        assert invocation is not None and profile is not None
        payload: Json = {
            **self._target,
            "profile_id": self.profile.text().strip(),
            "profile_revision": profile["revision"],
            "mode": self.mode.currentData(),
            "invocation": invocation,
        }
        self._invalidate_preview()
        self._preview_request = payload
        self._request("preview", payload)

    def _reparse_agent(self) -> None:
        invocation = self._selected_invocation()
        reason = self._reparse_unavailable_reason()
        if reason is not None:
            self.status.setText(reason)
            return
        assert invocation is not None
        self._request("reparse", {**self._target, "invocation": invocation})

    def _start_derived(self) -> None:
        source = self._current_source_key()
        reason = self._start_unavailable_reason()
        if reason is not None:
            self.status.setText(reason)
            return
        assert source is not None
        unresolved = self._unresolved_starts.get(source)
        if unresolved is not None:
            payload, start_context = unresolved
        else:
            assert self._preview_request is not None and self._preview_digest is not None
            if self._client_request_id is None:
                self._client_request_id = uuid4().hex
            payload = {
                **self._preview_request,
                "client_request_id": self._client_request_id,
                "expected_preview_digest": self._preview_digest,
            }
            start_context = {
                "source_workflow_id": source[0],
                "source_run_id": source[1],
                "preview_digest": self._preview_digest,
            }
            self._unresolved_starts[source] = (payload, start_context)
        self._request(
            "start",
            payload,
            start_context=start_context,
        )

    def _invalidate_preview(self) -> None:
        self._preview_request = None
        self._preview_digest = None
        self._preview_ready = False
        self._client_request_id = None
        self.plan_summary.clear()
        self._update_action_states()

    def _current_source_key(self) -> tuple[str, str] | None:
        workflow_id = self._target.get("workflow_id")
        run_id = self._target.get("run_id")
        if type(workflow_id) is not str or type(run_id) is not str:
            return None
        return workflow_id, run_id

    def _start_in_flight(self, source: tuple[str, str] | None) -> bool:
        return source is not None and any(
            (context.get("source_workflow_id"), context.get("source_run_id")) == source
            for context in self._start_requests.values()
        )

    def _profile_request(self) -> Json:
        return {
            "definition_id": self._identity["definition_id"],
            "profile_id": self.profile.text().strip(),
        }

    def _success(self, key: str, status: int, payload: object) -> None:
        start_context = self._start_requests.pop(key, None)
        if start_context is not None:
            if self._pending and self._pending[0] == key:
                self._pending = None
                self.rows.setEnabled(True)
            source = (
                str(start_context["source_workflow_id"]),
                str(start_context["source_run_id"]),
            )
            matches_current_source = self._active and self._current_source_key() == source
            matches_current_preview = (
                matches_current_source
                and self._preview_digest == start_context.get("preview_digest")
            )
            if (
                isinstance(payload, dict)
                and type(payload.get("workflow_id")) is str
                and type(payload.get("run_id")) is str
            ):
                self._unresolved_starts.pop(source, None)
            if not isinstance(payload, dict) or type(payload.get("run_id")) is not str:
                self._update_action_states()
                if matches_current_preview:
                    self.status.setText(tr("Debug data is unavailable."))
                return
            if type(payload.get("workflow_id")) is not str:
                self._update_action_states()
                if matches_current_preview:
                    self.status.setText(tr("Debug data is unavailable."))
                return
            self.derived_run_started.emit(
                {
                    **payload,
                    "source_workflow_id": start_context["source_workflow_id"],
                    "source_run_id": start_context["source_run_id"],
                    "client_request_id": start_context["client_request_id"],
                }
            )
            if matches_current_preview:
                self._invalidate_preview()
                self.status.setText(
                    tr("Started derived run {p0}", p0=str(payload.get("run_id", "")))
                )
            else:
                self._update_action_states()
            return
        if not self._pending or self._pending[0] != key:
            return
        op = self._pending[1]
        self._pending = None
        self.rows.setEnabled(True)
        if not isinstance(payload, dict):
            self.status.setText(tr("Debug data is unavailable."))
            self._update_action_states()
            return
        if op == "invocations":
            self._checkpoint_unavailable = False
            self._rows = payload["items"]
            self._identity = {
                "definition_id": payload["definition_id"],
                "definition_revision": payload["definition_revision"],
            }
            self.previous.setEnabled(self._offset > 0)
            self.following.setEnabled(len(self._rows) == _PAGE)
            with QSignalBlocker(self.rows):
                for row in self._rows:
                    self.rows.addItem(
                        f"{row['node_pointer']}  {row['iteration_vector']}  #{row['ordinal']}"
                    )
                self.rows.setCurrentIndex(0)
            self._update_action_states()
            if not self._rows:
                self.status.setText(tr("No recorded invocation."))
                return
            self._request("profile", self._profile_request())
        elif op == "profile":
            self._profile = payload
            self.revision.setText(f"r{payload['revision']}")
            self._inspect()
        elif op == "save":
            self._profile = None
            self._recovering = False
            self._request("profile", self._profile_request())
        elif op == "inspect":
            self._data = payload
            if self._recovering:
                self._request(
                    "profile_metadata",
                    {
                        **self._profile_request(),
                        "pin_keys": [
                            sha256_json({**payload["address"], "kind": kind})
                            for kind in ("PRE", "POST")
                        ],
                    },
                )
                return
            self.status.setText(tr("Changes apply only to the debug profile."))
            self._render()
        elif op == "profile_metadata":
            self._profile = payload
            self.revision.setText(f"r{payload['revision']}")
            self.status.setText(
                tr("Profile is too large to display. Replace or unpin the selected fixed value.")
            )
            self._render()
        elif op == "preview":
            digest = payload.get("preview_digest")
            if type(digest) is not str or len(digest) != 64:
                self._invalidate_preview()
                self.status.setText(tr("Preview is unavailable."))
                return
            self._preview_digest = digest
            self._preview_ready = _preview_is_executable(payload)
            self.plan_summary.setPlainText(_preview_summary(payload, digest))
            self._update_action_states()
            current_source = self._current_source_key()
            unresolved = (
                self._unresolved_starts.get(current_source) if current_source is not None else None
            )
            if unresolved is not None:
                self.status.setText(
                    tr("An earlier start is unresolved; Start retries its original request.")
                )
            else:
                self.status.setText(
                    tr("Preview is ready to start.")
                    if self._preview_ready
                    else tr("Preview has unresolved items and cannot start.")
                )
        elif op == "reparse":
            self.status.setText(_reparse_summary(payload))
            self._update_action_states()
        elif op == "start":
            self.status.setText(tr("Derived run request finished."))

    def _failed(self, key: str, status: int, code: str) -> None:
        start_context = self._start_requests.pop(key, None)
        if start_context is not None:
            if self._pending and self._pending[0] == key:
                self._pending = None
                self.rows.setEnabled(True)
            source = (
                str(start_context["source_workflow_id"]),
                str(start_context["source_run_id"]),
            )
            matches_current_source = self._active and self._current_source_key() == source
            matches_current_preview = (
                matches_current_source
                and self._preview_digest == start_context.get("preview_digest")
            )
            if code == "debug_checkpoint_missing":
                if matches_current_source:
                    self._checkpoint_unavailable = True
                if matches_current_preview:
                    self._invalidate_preview()
                    self.status.setText(tr("This run has no execution checkpoint evidence."))
                else:
                    self._update_action_states()
                return
            if code in {"debug_preview_stale", "debug_plan_unresolved"}:
                self._unresolved_starts.pop(source, None)
                if matches_current_preview:
                    self._invalidate_preview()
                    self.status.setText(tr("Preview is no longer executable. Preview again."))
                else:
                    self._update_action_states()
            else:
                self._update_action_states()
                if matches_current_preview:
                    self.status.setText(tr("Derived run start failed.") + f" ({status}: {code})")
            return
        if not self._pending or self._pending[0] != key:
            return
        op = self._pending[1]
        self._pending = None
        self.rows.setEnabled(True)
        if op == "profile" and status == 404:
            self._success_empty_profile()
            return
        if op == "profile" and code == "response_too_large":
            self._profile = None
            self._recovering = True
            self._inspect(include_variables=False)
            return
        if code == "debug_checkpoint_missing":
            self._checkpoint_unavailable = True
            self._invalidate_preview()
            self.status.setText(tr("This run has no execution checkpoint evidence."))
            return
        if op == "preview":
            self._invalidate_preview()
            self.status.setText(
                tr("Preview is no longer executable. Preview again.")
                if code == "debug_preview_stale"
                else tr("Preview is unavailable.") + f" ({status}: {code})"
            )
            return
        if op == "reparse":
            self.status.setText(tr("Saved Agent reparse is unavailable.") + f" ({status}: {code})")
            self._update_action_states()
            return
        if op == "save" and code == "debug_profile_too_large":
            self.status.setText(tr("Profile is too large to save. Reduce or unpin a fixed value."))
            self.save.setEnabled(True)
            self.remove.setEnabled(self._pin is not None)
            return
        if op == "inspect" and status == 413 and self._auto_variables:
            self._inspect(include_variables=False)
            return
        self.status.setText(
            tr("Profile changed. Reload before saving.")
            if status == 409
            else tr("Debug data is unavailable.") + f" ({status})"
        )
        self._update_action_states()

    def _success_empty_profile(self) -> None:
        self._profile = {"revision": 0, "pins": {}}
        self.revision.setText(tr("New profile"))
        self._inspect()

    def _inspect(self, *, include_variables: bool = True) -> None:
        self._invalidate_preview()
        if self._pending and self._pending[1] in ("save", "profile"):
            return
        self._auto_variables = include_variables
        index = self.rows.currentIndex()
        if (self._profile is None and not self._recovering) or not 0 <= index < len(self._rows):
            return
        self._data = {}
        self._render()
        self._request(
            "inspect",
            {
                **self._target,
                "invocation": self._rows[index],
                "include_variables": self._auto_variables,
                "address_only": self._recovering,
            },
        )

    def _selected(self) -> Json:
        data: Json = self._data.get("pre" if self.phase.currentIndex() == 0 else "post") or {}
        return data

    def _render(self) -> None:
        data = self._selected()
        variables = data.get("variables", {})
        self.tree.display(data.get("value"), present=bool(data.get("present")))
        self.variables.display(variables.get("value"), present=bool(variables.get("present")))
        self._pin = None
        self.editor.clear()
        profile = self._profile or {}
        compatible = profile.get(
            "definition_revision", self._identity.get("definition_revision")
        ) == self._identity.get("definition_revision")
        if self._data:
            address = {
                **self._data["address"],
                "kind": "PRE" if self.phase.currentIndex() == 0 else "POST",
            }
            if compatible:
                key = sha256_json(address)
                pin = profile.get("pins", {}).get(key)
                if pin is not None:
                    self._pin = key
                    self._set_json(pin["value"])
                elif self._recovering and key in profile.get("pin_keys", ()):
                    self._pin = key
            if self._pin is None and data.get("present"):
                self._set_json(data["value"])
        can_save = (
            bool(self._data)
            and self._profile is not None
            and compatible
            and not self._pending
            and (not self._recovering or self._pin is not None)
        )
        self.save.setEnabled(can_save)
        self.remove.setEnabled(can_save and self._pin is not None)
        self.use.setEnabled(bool(data.get("present")))
        origin = data.get("origin", "") if data.get("present") else tr("Missing")
        if self._pin is not None and not self._recovering:
            origin += " · " + profile["pins"][self._pin]["origin"]
        self.origin.setText("" if self._recovering else origin)
        if not compatible:
            self.status.setText(tr("Profile belongs to another definition revision."))

    def _set_json(self, value: Any) -> None:
        self.editor.setPlainText(json.dumps(value, ensure_ascii=False, indent=2))

    def _copy_saved(self) -> None:
        self._set_json(self._selected()["value"])
        self.tabs.setCurrentWidget(self.editor)

    def _save(self) -> None:
        try:
            value = parse_strict_json(self.editor.toPlainText())
        except ValueError:
            self.status.setText(tr("Invalid JSON."))
            return
        data = self._selected()
        change: Json
        if self._pin:
            change = {"action": "edit", "key": self._pin, "value": value}
        elif data.get("present"):
            change = {"action": "import", "source": data["source"]}
            if canonical_json(value) != canonical_json(data["value"]):
                change["value"] = value
        else:
            address = {
                **self._data["address"],
                "kind": "PRE" if self.phase.currentIndex() == 0 else "POST",
            }
            change = {"action": "pin", "address": address, "value": value}
        self._mutate(change)

    def _remove(self) -> None:
        if self._pin:
            self._mutate({"action": "remove", "key": self._pin})

    def _mutate(self, change: Json) -> None:
        if self._pending or self._profile is None:
            return
        self._invalidate_preview()
        self._request(
            "save",
            {
                **self._identity,
                **self._profile_request(),
                "expected_revision": self._profile["revision"],
                "mutation_id": uuid4().hex,
                "change": change,
            },
        )

    def _load_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, tr("Import JSON"), "", "JSON (*.json)")
        if path:
            try:
                self._set_json(parse_strict_json(Path(path).read_bytes()))
                self.tabs.setCurrentWidget(self.editor)
            except (OSError, ValueError):
                self.status.setText(tr("Invalid JSON."))

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, tr("Export JSON"), "", "JSON (*.json)")
        if path:
            try:
                value = parse_strict_json(self.editor.toPlainText())
                Path(path).write_text(canonical_json(value) + "\n", encoding="utf-8")
            except (OSError, ValueError):
                self.status.setText(tr("Could not export JSON."))


def _preview_is_executable(payload: Json) -> bool:
    items = payload.get("items")
    unresolved = payload.get("unresolved")
    return (
        payload.get("dynamic") is False
        and payload.get("truncated") is False
        and isinstance(items, list)
        and bool(items)
        and isinstance(unresolved, list)
        and not unresolved
        and all(
            isinstance(item, dict) and item.get("action") in {"execute", "reuse", "skip_candidate"}
            for item in items
        )
    )


def _reparse_summary(payload: Json) -> str:
    status = payload.get("status", "unavailable")
    lines = [tr("Saved Agent reparse: {p0}", p0=str(status))]
    reason = payload.get("reason_code")
    if type(reason) is str and reason:
        lines.append(tr("Reparse reason: {p0}", p0=reason))
    items = payload.get("items")
    if not isinstance(items, list):
        return "\n".join(lines)
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        lines.append(
            tr(
                "Reparse item {p0}: {p1}; reason {p2}; format {p3}; "
                "parser {p4}; stored result matches {p5}",
                p0=str(index),
                p1=str(item.get("status", "unknown")),
                p2=str(item.get("reason_code") or "none"),
                p3=str(item.get("response_format") or "unknown"),
                p4=str(item.get("parse_kind") or "unknown"),
                p5=str(item.get("stored_result_matches", "unknown")),
            )
        )
    return "\n".join(lines)


def _preview_summary(payload: Json, digest: str) -> str:
    lines = [
        tr("Mode: {p0}", p0=tr(str(payload.get("mode", "unknown")).title())),
        tr("Preview digest: {p0}", p0=digest),
    ]
    target = payload.get("target")
    target = target if isinstance(target, dict) else {}
    lines.append(
        tr(
            "Target run: {p0} / execution: {p1}",
            p0=str(target.get("run_id", "unknown")),
            p1=str(target.get("execution_id", "unknown")),
        )
    )
    selected = target.get("selected")
    selected = selected if isinstance(selected, dict) else {}
    lines.append(
        tr(
            "Selected: {p0} · {p1} · iter {p2} · #{p3}",
            p0=str(selected.get("node_pointer", "unknown")),
            p1=str(selected.get("scope", "unknown")),
            p2=str(selected.get("iteration_vector", [])),
            p3=str(selected.get("ordinal", "unknown")),
        )
    )
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            identity = item.get("identity")
            identity = identity if isinstance(identity, dict) else {}
            action = item.get("action", "unknown")
            lines.append(
                tr(
                    "Position {p0}: {p1} · {p2} · {p3} · iter {p4} · #{p5}",
                    p0=str(item.get("position", "?")),
                    p1=tr(str(action)),
                    p2=str(identity.get("node_pointer", "")),
                    p3=str(item.get("scope", "")),
                    p4=str(item.get("iteration_vector", [])),
                    p5=str(identity.get("ordinal", "")),
                )
            )
            input_data = item.get("input")
            if isinstance(input_data, dict):
                lines.append(
                    tr(
                        "Input: {p0} ({p1}; origin {p2})",
                        p0=str(input_data.get("source", "unknown")),
                        p1=str(input_data.get("status", "unknown")),
                        p2=str(input_data.get("origin", input_data.get("source", "unknown"))),
                    )
                )
            output_data = item.get("output")
            if isinstance(output_data, dict):
                lines.append(
                    tr(
                        "Output: {p0} ({p1}; origin {p2})",
                        p0=str(output_data.get("source", "checkpoint")),
                        p1=str(output_data.get("status", "unknown")),
                        p2=str(output_data.get("origin", output_data.get("source", "unknown"))),
                    )
                )
            evidence = item.get("state_evidence")
            verification = evidence.get("verification") if isinstance(evidence, dict) else None
            if isinstance(verification, dict) and "agent_saved_text_reparse" in verification:
                lines.append(
                    tr(
                        "Saved Agent text: {p0}",
                        p0=str(verification.get("agent_saved_text_reparse")),
                    )
                )
    unresolved = payload.get("unresolved")
    lines.append(
        tr("Unresolved items: {p0}", p0=len(unresolved) if isinstance(unresolved, list) else 0)
    )
    return "\n".join(lines)
