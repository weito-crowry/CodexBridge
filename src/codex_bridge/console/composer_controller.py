from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, Signal

from .history_metadata import (
    HistoryAccessSummary,
    HistoryModelSummary,
    summarize_turn_access_metadata,
    summarize_turn_model_metadata,
)
from .i18n import tr

if TYPE_CHECKING:
    from .api_client import ApiClient

_ACTIVE_STATES = frozenset({"in_progress", "needs_approval", "needs_input"})
_TERMINAL_STATES = frozenset({"completed", "interrupted", "failed"})
_MAX_PROMPT_CHARS = 32_000


@dataclass(frozen=True, slots=True)
class DraftOptions:
    model: str | None = None
    effort: str | None = None
    access: str = "inherit"


@dataclass(frozen=True, slots=True)
class SelectionContext:
    thread_id: str | None
    generation: int


@dataclass(frozen=True, slots=True)
class ControlContext:
    available: bool
    token: str | None
    generation: int


@dataclass(frozen=True, slots=True)
class ComposerModelOption:
    label: str
    model_id: str


@dataclass(frozen=True, slots=True)
class ComposerReadonlyMetadata:
    model: str | None
    effort: str | None
    access: str | None
    model_tooltip: str | None = None
    effort_tooltip: str | None = None
    access_tooltip: str | None = None


@dataclass(frozen=True, slots=True)
class ComposerState:
    draft_key: str
    is_new_draft: bool
    thread_id: str | None
    target: str
    prompt: str
    attachments: tuple[str, ...]
    allowed_cwds: tuple[str, ...]
    cwd: str | None
    model_options: tuple[ComposerModelOption, ...]
    model: str | None
    effort_options: tuple[str, ...]
    effort: str | None
    access: str
    readonly_metadata: ComposerReadonlyMetadata
    capabilities_available: bool
    control_available: bool
    status: str
    status_is_error: bool
    send_enabled: bool
    stop_visible: bool
    stop_enabled: bool


@dataclass(frozen=True, slots=True)
class SendContext:
    key: str
    request_id: str
    draft_key: str
    prompt: str
    attachments: tuple[str, ...]
    thread_id: str | None
    cwd: str | None
    model: str | None
    effort: str | None
    access: str


@dataclass(frozen=True, slots=True)
class StopContext:
    key: str
    request_id: str
    thread_id: str
    turn_id: str


@dataclass(frozen=True, slots=True)
class StatusRequestContext:
    thread_id: str
    selection_generation: int | None
    bridge_generation: int
    confirms_stop: bool


@dataclass(frozen=True, slots=True)
class ThreadMetadataSnapshot:
    thread_id: str
    selection_generation: int
    state: str | None
    model: str | None
    effort: str | None
    sandbox_mode: str | None


class ComposerController(QObject):
    """Owns Composer drafts, state, and authenticated operations without a view."""

    state_changed = Signal(object)

    def __init__(
        self,
        api_client: ApiClient,
        *,
        allowed_roots: Sequence[str] = (),
        selection_context: Callable[[], SelectionContext],
        control_context: Callable[[], ControlContext],
        thread_lookup: Callable[[str], Mapping[str, object] | None],
        refresh_threads: Callable[[], None],
        refresh_selected_status: Callable[[], None],
        request_thread_selection: Callable[[str], bool],
        full_access_confirmation: Callable[[], bool] | None = None,
        activity_is_current: Callable[[int, object], bool] | None = None,
        process_selected_status_signals: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._client = api_client
        self._selection_context = selection_context
        self._control_context = control_context
        self._thread_lookup_callback = thread_lookup
        self._refresh_threads_callback = refresh_threads
        self._refresh_selected_status_callback = refresh_selected_status
        self._request_thread_selection = request_thread_selection
        self._activity_is_current = activity_is_current
        self._process_selected_status_signals = process_selected_status_signals
        self._allowed_roots = tuple(allowed_roots)
        self._confirm_full_access = full_access_confirmation or (lambda: False)
        self._drafts: dict[str, str] = {"new:unselected": ""}
        self._draft_attachments: dict[str, tuple[str, ...]] = {"new:unselected": ()}
        self._draft_options: dict[str, DraftOptions] = {}
        self._draft_cwds: dict[str, str | None] = {}
        self._thread_states: dict[str, tuple[str | None, str | None, bool]] = {}
        self._active_thread_metadata: ThreadMetadataSnapshot | None = None
        self._metadata_selection: tuple[str, int] | None = None
        self._history_model_summary: HistoryModelSummary | None = None
        self._history_access_summary: HistoryAccessSummary | None = None
        self._unknown_sends: dict[str, SendContext] = {}
        self._awaiting_turns: dict[str, str] = {}
        self._current_draft_key = "new:unselected"
        self._current_thread_id: str | None = None
        self._current_cwd: str | None = None
        self._is_new_draft = False
        self._control_available = False
        self._control_generation: int | None = None
        self._capabilities_key: str | None = None
        self._capabilities_sequence = 0
        self._capabilities_available = False
        self._models: dict[str, tuple[str, tuple[str, ...], str | None]] = {}
        self._default_model: str | None = None
        self._default_effort: str | None = None
        self._send_contexts: dict[str, SendContext] = {}
        self._active_send_key: str | None = None
        self._stop_contexts: dict[str, StopContext] = {}
        self._active_stop_key: str | None = None
        self._status_requests: dict[str, StatusRequestContext] = {}
        self._status_request_sequence = 0
        self._stop_waiting_for_status: tuple[str, str] | None = None
        self._stop_target: tuple[str, str] | None = None
        self._stop_target_selection: SelectionContext | None = None
        self._current_state: tuple[str | None, str | None, bool] | None = None
        self._pending_create_selection: tuple[str, str] | None = None
        self._pending_create_notice_shown = False
        self._status_messages: dict[str, tuple[str, bool]] = {}
        self._last_published_state: ComposerState | None = None
        self._connect_api_signals()
        self._publish_state()

    @property
    def state(self) -> ComposerState:
        return self._build_state()

    @property
    def control_available(self) -> bool:
        return self._control_available

    def _connect_api_signals(self) -> None:
        for name, slot in (
            ("composer_json_succeeded", self._on_composer_success),
            ("composer_json_failed", self._on_composer_failure),
            ("json_succeeded", self._on_json_success),
            ("json_failed", self._on_json_failure),
            ("activity_received", self._on_activity),
        ):
            signal = getattr(self._client, name, None)
            if signal is not None:
                signal.connect(slot)

    def set_control_available(self, available: bool) -> None:
        can_call_control = callable(getattr(self._client, "get_control_json", None)) and callable(
            getattr(self._client, "post_control_json", None)
        )
        context = self._control_context()
        available = bool(
            available
            and context.available
            and can_call_control
            and isinstance(context.token, str)
            and context.token
        )
        generation_changed = (
            self._control_generation is not None and self._control_generation != context.generation
        )
        availability_changed = available != self._control_available
        self._control_generation = context.generation
        if not availability_changed and not generation_changed:
            self._publish_state()
            return
        self._control_available = available
        self._status_requests.clear()
        self._stop_target = None
        self._stop_target_selection = None
        self._stop_waiting_for_status = None
        if generation_changed:
            self._thread_states.clear()
            self._current_state = None
            self._active_thread_metadata = None
        if available:
            self._capabilities_key = None
            self._capabilities_available = False
            self._models.clear()
            self._request_capabilities()
        else:
            self._capabilities_available = False
            self._capabilities_key = None
            self._models.clear()
        self._publish_state()

    def sync_bridge_ownership(self) -> None:
        self.set_control_available(self._control_context().available)

    def select_thread(self, thread_id: str | None) -> None:
        self._pending_create_selection = None
        self._pending_create_notice_shown = False
        self._current_thread_id = thread_id
        selection = self._selection_context()
        self._metadata_selection = (
            (thread_id, selection.generation)
            if isinstance(thread_id, str) and selection.thread_id == thread_id
            else None
        )
        self._active_thread_metadata = None
        self._history_model_summary = None
        self._history_access_summary = None
        self._current_cwd = None
        self._is_new_draft = False
        self._current_draft_key = f"thread:{thread_id}" if thread_id else "new:unselected"
        self._drafts.setdefault(self._current_draft_key, "")
        self._draft_attachments.setdefault(self._current_draft_key, ())
        self._current_state = None
        self._stop_target = None
        self._stop_target_selection = None
        self._stop_waiting_for_status = None
        if thread_id is not None:
            self._thread_states.pop(thread_id, None)
        self._publish_state()

    def restore_thread_from_new_draft(self, thread_id: str) -> bool:
        """Return to the still-selected thread without discarding its current observations."""
        selection = self._selection_context()
        if not self._is_new_draft or selection.thread_id != thread_id:
            return False

        metadata = self._active_thread_metadata
        if (
            metadata is None
            or metadata.thread_id != thread_id
            or metadata.selection_generation != selection.generation
        ):
            metadata = None
        observed_state = self._thread_states.get(thread_id)

        self._pending_create_selection = None
        self._pending_create_notice_shown = False
        self._current_thread_id = thread_id
        self._metadata_selection = (thread_id, selection.generation)
        self._active_thread_metadata = metadata
        self._history_model_summary = None
        self._history_access_summary = None
        self._current_cwd = None
        self._is_new_draft = False
        self._current_draft_key = f"thread:{thread_id}"
        self._drafts.setdefault(self._current_draft_key, "")
        self._draft_attachments.setdefault(self._current_draft_key, ())
        self._current_state = observed_state
        self._stop_target = None
        self._stop_target_selection = None
        self._stop_waiting_for_status = None
        if (
            observed_state is not None
            and observed_state[0] == "in_progress"
            and isinstance(observed_state[1], str)
            and observed_state[1]
            and not observed_state[2]
        ):
            self._stop_target = (thread_id, observed_state[1])
            self._stop_target_selection = selection
        self._set_thread_state_message(observed_state)
        self._publish_state()
        return True

    def apply_history_model_metadata(
        self,
        thread_id: str,
        selection_generation: int,
        turn_ids: Sequence[str],
        turn_model_metadata: Mapping[str, object],
        *,
        turn_access_metadata: Mapping[str, object] | None = None,
    ) -> None:
        if not self._is_current_metadata_selection(thread_id, selection_generation):
            return
        self._history_model_summary = summarize_turn_model_metadata(turn_ids, turn_model_metadata)
        self._history_access_summary = summarize_turn_access_metadata(
            turn_ids, turn_access_metadata or {}
        )
        status = self._active_thread_metadata
        if (
            status is not None
            and status.thread_id == thread_id
            and status.selection_generation == selection_generation
            and status.state == "not_loaded"
        ):
            self._publish_state()

    def thread_updated(self, thread_id: str) -> None:
        """Refresh state derived from the selected thread after a list mutation."""
        if not self._is_new_draft and self._current_thread_id == thread_id:
            self._publish_state()

    def _is_current_metadata_selection(self, thread_id: str, generation: int) -> bool:
        return (
            not self._is_new_draft
            and self._current_thread_id == thread_id
            and self._metadata_selection == (thread_id, generation)
            and self._selection_context() == SelectionContext(thread_id, generation)
        )

    def open_new_thread_draft(self, cwd: str | None) -> None:
        """Open a local draft; no API request is made until the first Send."""
        self._pending_create_selection = None
        self._pending_create_notice_shown = False
        self._current_thread_id = None
        self._history_model_summary = None
        self._history_access_summary = None
        self._is_new_draft = True
        candidate = cwd if isinstance(cwd, str) and cwd.strip() else None
        draft_key = self._new_draft_key(candidate)
        self._current_cwd = self._draft_cwds.get(draft_key, candidate)
        self._current_draft_key = draft_key
        self._drafts.setdefault(self._current_draft_key, "")
        self._draft_attachments.setdefault(self._current_draft_key, ())
        self._draft_options.setdefault(self._current_draft_key, DraftOptions())
        self._draft_cwds.setdefault(self._current_draft_key, candidate)
        self._current_state = None
        self._stop_target = None
        self._stop_target_selection = None
        self._publish_state()

    def start_new_thread_from_selection(self) -> None:
        if self._is_new_draft:
            self.open_new_thread_draft(self._current_cwd)
            return
        cwd: str | None = None
        thread_id = self._selection_context().thread_id
        thread = self._thread_for_id(thread_id)
        raw_cwd = thread.get("cwd") if isinstance(thread, Mapping) else None
        if isinstance(raw_cwd, str) and os.path.isabs(raw_cwd) and os.path.isdir(raw_cwd):
            cwd = raw_cwd
        self.open_new_thread_draft(cwd)

    @staticmethod
    def _new_draft_key(cwd: str | None) -> str:
        if cwd is None or not cwd.strip():
            return "new:unselected"
        canonical = os.path.realpath(os.path.abspath(os.path.normpath(cwd)))
        canonical = os.path.normcase(canonical)
        return f"new:{canonical}"

    def update_prompt(self, prompt: str) -> None:
        if self._drafts.get(self._current_draft_key) == prompt:
            return
        self._drafts[self._current_draft_key] = prompt
        self._publish_state()

    def update_attachments(self, paths: Sequence[str]) -> None:
        attachments = tuple(paths)
        if self._draft_attachments.get(self._current_draft_key, ()) == attachments:
            return
        self._draft_attachments[self._current_draft_key] = attachments
        self._publish_state()

    def report_attachment_notice(self, message: str) -> None:
        self._set_status(message, error=True)

    def change_cwd(self, value: str) -> None:
        if not self._is_new_draft:
            return
        cwd = value if value.strip() else None
        self._draft_cwds[self._current_draft_key] = self._current_cwd
        self._current_draft_key = self._new_draft_key(cwd)
        self._current_cwd = self._draft_cwds.get(self._current_draft_key, cwd)
        self._drafts.setdefault(self._current_draft_key, "")
        self._draft_attachments.setdefault(self._current_draft_key, ())
        self._draft_options.setdefault(self._current_draft_key, DraftOptions())
        self._draft_cwds.setdefault(self._current_draft_key, self._current_cwd)
        self._publish_state()

    def select_model(self, model: str | None) -> None:
        if not self._is_new_draft:
            return
        if model is not None and model not in self._models:
            return
        options = self._draft_options.get(self._current_draft_key, DraftOptions())
        effort = options.effort
        if model is None:
            effort = None
        elif model in self._models:
            _label, supported, default_effort = self._models[model]
            if effort not in supported:
                effort = default_effort if default_effort in supported else None
                if effort is None and supported:
                    effort = supported[0]
        self._draft_options[self._current_draft_key] = DraftOptions(
            model=model, effort=effort, access=options.access
        )
        self._publish_state()

    def select_effort(self, effort: str | None) -> None:
        if not self._is_new_draft:
            return
        options = self._draft_options.get(self._current_draft_key, DraftOptions())
        model = options.model
        supported = self._models.get(model, ("", (), None))[1] if model is not None else ()
        if effort not in supported:
            effort = None
        self._draft_options[self._current_draft_key] = DraftOptions(
            model=model, effort=effort, access=options.access
        )
        self._publish_state()

    def select_access(self, access: str) -> None:
        if not self._is_new_draft or access not in {"inherit", "danger-full-access"}:
            return
        options = self._draft_options.get(self._current_draft_key, DraftOptions())
        self._draft_options[self._current_draft_key] = DraftOptions(
            model=options.model,
            effort=options.effort,
            access=access,
        )
        self._publish_state()

    def _request_capabilities(self) -> None:
        control = self._control_context()
        getter = getattr(self._client, "get_control_json", None)
        if (
            not self._control_available
            or not control.available
            or not isinstance(control.token, str)
            or not control.token
            or not callable(getter)
        ):
            return
        self._capabilities_sequence += 1
        key = f"composer:capabilities:{self._capabilities_sequence}"
        self._capabilities_key = key
        if not getter("/ui-api/control/capabilities", control.token, key=key):
            self._capabilities_key = None
            self._capabilities_available = False
            self._publish_state()

    def _apply_capabilities(self, payload: object) -> None:
        if not isinstance(payload, Mapping):
            self._capabilities_available = False
            self._models.clear()
            self._publish_state()
            return
        raw_models = payload.get("models")
        raw_defaults = payload.get("defaults")
        models: dict[str, tuple[str, tuple[str, ...], str | None]] = {}
        if isinstance(raw_models, list):
            for raw_model in raw_models:
                if not isinstance(raw_model, Mapping):
                    continue
                model = raw_model.get("model")
                if not isinstance(model, str) or not model.strip():
                    continue
                display = raw_model.get("display_name")
                label = display if isinstance(display, str) and display.strip() else model
                raw_efforts = raw_model.get("reasoning_efforts")
                efforts = (
                    tuple(
                        dict.fromkeys(
                            entry["id"]
                            for entry in raw_efforts
                            if isinstance(entry, Mapping)
                            and isinstance(entry.get("id"), str)
                            and entry["id"].strip()
                        )
                    )
                    if isinstance(raw_efforts, list)
                    else ()
                )
                raw_default_effort = raw_model.get("default_reasoning_effort")
                default_effort = (
                    raw_default_effort
                    if isinstance(raw_default_effort, str) and raw_default_effort in efforts
                    else None
                )
                models[model] = (label, efforts, default_effort)
        defaults = raw_defaults if isinstance(raw_defaults, Mapping) else {}
        default_model = defaults.get("model")
        self._default_model = default_model if isinstance(default_model, str) else None
        default_effort = defaults.get("reasoning_effort")
        self._default_effort = default_effort if isinstance(default_effort, str) else None
        self._models = models
        self._capabilities_available = bool(models)
        for key, options in tuple(self._draft_options.items()):
            if options.model not in models:
                self._draft_options[key] = DraftOptions(access=options.access)
                continue
            supported = models[options.model][1]
            effort = options.effort
            if effort is not None and effort not in supported:
                self._draft_options[key] = DraftOptions(model=options.model, access=options.access)
        self._publish_state()

    def _thread_for_id(self, thread_id: str | None) -> Mapping[str, object] | None:
        if thread_id is None:
            return None
        thread = self._thread_lookup_callback(thread_id)
        return thread if isinstance(thread, Mapping) else None

    @staticmethod
    def _new_target_text(cwd: str | None) -> str:
        return tr("New thread draft · CWD: {p0}", p0=cwd or tr("Not selected"))

    @staticmethod
    def _existing_target_text(thread_id: str, thread: Mapping[str, object] | None) -> str:
        name = thread.get("name") if thread is not None else None
        cwd = thread.get("cwd") if thread is not None else None
        display_name = name if isinstance(name, str) and name.strip() else tr("Untitled thread")
        project = cwd if isinstance(cwd, str) and cwd.strip() else tr("Project: Unknown")
        return tr("Thread: {p0} · {p1} · ID {p2}…", p0=display_name, p1=project, p2=thread_id[:8])

    def _set_status(self, text: str, *, error: bool = False) -> None:
        self._status_messages[self._current_draft_key] = (text, error)
        self._publish_state()

    def _set_thread_state_message(self, state: tuple[str | None, str | None, bool] | None) -> None:
        if state is None:
            message = ""
        else:
            state_name, _turn_id, pending = state
            if pending or state_name in {"needs_approval", "needs_input", "needs_user_input"}:
                message = tr("Approval or input required. Check the Activity pane")
            elif state_name == "in_progress":
                message = tr("Turn is running")
            elif state_name in _TERMINAL_STATES:
                message = tr("Turn has ended")
            else:
                message = ""
        self._status_messages[self._current_draft_key] = (message, False)

    def _has_control_access(self) -> bool:
        context = self._control_context()
        return bool(
            self._control_available
            and context.available
            and isinstance(context.token, str)
            and context.token
            and callable(getattr(self._client, "get_control_json", None))
            and callable(getattr(self._client, "post_control_json", None))
        )

    def _readonly_metadata(self) -> ComposerReadonlyMetadata:
        if self._is_new_draft:
            return ComposerReadonlyMetadata(None, None, None)
        thread_id = self._current_thread_id
        if thread_id is None:
            return ComposerReadonlyMetadata(None, None, None)
        snapshot = self._active_thread_metadata
        if (
            snapshot is not None
            and snapshot.thread_id == thread_id
            and self._metadata_selection == (thread_id, snapshot.selection_generation)
            and self._is_current_metadata_selection(thread_id, snapshot.selection_generation)
        ):
            if snapshot.state == "not_loaded":
                model_summary = self._history_model_summary
                access_summary = self._history_access_summary
                return ComposerReadonlyMetadata(
                    model_summary.model if model_summary is not None else None,
                    model_summary.effort if model_summary is not None else None,
                    access_summary.access if access_summary is not None else None,
                    model_summary.model_tooltip if model_summary is not None else None,
                    model_summary.effort_tooltip if model_summary is not None else None,
                    access_summary.tooltip if access_summary is not None else None,
                )
            return ComposerReadonlyMetadata(snapshot.model, snapshot.effort, snapshot.sandbox_mode)
        return ComposerReadonlyMetadata(None, None, None)

    def _build_state(self) -> ComposerState:
        prompt = self._drafts.get(self._current_draft_key, "")
        attachments = tuple(self._draft_attachments.get(self._current_draft_key, ()))
        options = self._draft_options.get(self._current_draft_key, DraftOptions())
        has_content = bool(prompt.strip())
        under_limit = len(prompt) <= _MAX_PROMPT_CHARS
        has_target = self._current_thread_id is not None or (
            self._is_new_draft and self._current_cwd is not None
        )
        blocked_state = False
        if self._current_state is not None:
            state, _turn_id, pending = self._current_state
            blocked_state = pending or state in _ACTIVE_STATES
        control_available = self._has_control_access()
        can_send = (
            control_available
            and has_content
            and under_limit
            and has_target
            and self._active_send_key is None
            and self._active_stop_key is None
            and self._current_draft_key not in self._unknown_sends
            and not blocked_state
            and not (
                self._current_thread_id is not None
                and self._current_thread_id in self._awaiting_turns
            )
        )
        selection = self._selection_context()
        target_matches = (
            self._stop_target is not None
            and not self._is_new_draft
            and self._current_thread_id == self._stop_target[0]
            and selection.thread_id == self._stop_target[0]
            and self._stop_target_selection == selection
        )
        stop_visible = bool(target_matches and not (self._current_state or (None, None, False))[2])
        stop_enabled = False
        if target_matches and self._stop_target is not None:
            stop_enabled = bool(
                control_available
                and self._current_state == ("in_progress", self._stop_target[1], False)
                and self._active_stop_key is None
                and self._stop_waiting_for_status is None
            )
        message, is_error = self._status_messages.get(self._current_draft_key, ("", False))
        if not message and not control_available:
            message = tr("Connect to a Console-managed Bridge to use Send / Stop")
        target = (
            self._new_target_text(self._current_cwd)
            if self._is_new_draft
            else self._existing_target_text(
                self._current_thread_id,
                self._thread_for_id(self._current_thread_id),
            )
            if self._current_thread_id is not None
            else tr("Select a thread or start a new thread")
        )
        model_options = tuple(
            ComposerModelOption(
                f"{label} ({model})" if label != model else model,
                model,
            )
            for model, (label, _efforts, _default) in self._models.items()
        )
        effort_options = (
            self._models[options.model][1]
            if self._is_new_draft and options.model is not None and options.model in self._models
            else ()
        )
        return ComposerState(
            draft_key=self._current_draft_key,
            is_new_draft=self._is_new_draft,
            thread_id=self._current_thread_id,
            target=target,
            prompt=prompt,
            attachments=attachments,
            allowed_cwds=tuple(self._allowed_roots),
            cwd=self._current_cwd if self._is_new_draft else None,
            model_options=model_options,
            model=options.model if self._is_new_draft else None,
            effort_options=tuple(effort_options) if self._is_new_draft else (),
            effort=options.effort if self._is_new_draft else None,
            access=options.access if self._is_new_draft else "inherit",
            readonly_metadata=self._readonly_metadata(),
            capabilities_available=self._capabilities_available,
            control_available=control_available,
            status=message,
            status_is_error=is_error,
            send_enabled=can_send,
            stop_visible=stop_visible,
            stop_enabled=stop_enabled,
        )

    def _publish_state(self) -> None:
        state = self._build_state()
        if state == self._last_published_state:
            return
        self._last_published_state = state
        self.state_changed.emit(state)

    def send(self) -> bool:
        state = self._build_state()
        if not state.send_enabled:
            prompt = state.prompt
            if len(prompt) > _MAX_PROMPT_CHARS:
                self._set_status(tr("Enter no more than 32,000 characters"), error=True)
            elif not prompt.strip():
                self._set_status(tr("Enter a message"))
            elif self._is_new_draft and self._current_cwd is None:
                self._set_status(tr("Select a CWD for the new thread"), error=True)
            return False

        options = self._draft_options.get(self._current_draft_key, DraftOptions())
        confirmation_context = (
            self._current_draft_key,
            self._current_thread_id,
            self._current_cwd,
            self._is_new_draft,
            state.prompt,
            state.attachments,
            options,
            self._selection_context(),
            self._control_context(),
            self._control_available,
        )
        if self._is_new_draft and options.access == "danger-full-access":
            if not self._confirm_full_access():
                self._set_status_for_key(state.draft_key, tr("Confirm Full Access before sending"))
                return False
            current_confirmation_context = (
                self._current_draft_key,
                self._current_thread_id,
                self._current_cwd,
                self._is_new_draft,
                self._drafts.get(self._current_draft_key, ""),
                self._draft_attachments.get(self._current_draft_key, ()),
                self._draft_options.get(self._current_draft_key, DraftOptions()),
                self._selection_context(),
                self._control_context(),
                self._control_available,
            )
            if (
                current_confirmation_context != confirmation_context
                or not self._build_state().send_enabled
            ):
                self._set_status_for_key(
                    state.draft_key, tr("Composer changed while confirming Full Access"), error=True
                )
                return False
        request_id = str(uuid4())
        key = f"composer:send:{request_id}"
        thread_id = self._current_thread_id
        context = SendContext(
            key=key,
            request_id=request_id,
            draft_key=self._current_draft_key,
            prompt=state.prompt,
            attachments=state.attachments,
            thread_id=thread_id,
            cwd=self._current_cwd if self._is_new_draft else None,
            model=options.model if self._is_new_draft else None,
            effort=options.effort if self._is_new_draft and options.model else None,
            access=options.access if self._is_new_draft else "inherit",
        )
        payload: dict[str, object] = {"client_request_id": request_id, "prompt": context.prompt}
        if context.attachments:
            payload["attachments"] = list(context.attachments)
        if thread_id is None:
            payload["cwd"] = context.cwd or ""
            payload["sandbox_mode"] = context.access
            if context.access == "danger-full-access":
                payload["confirm_full_access"] = True
            if context.model is not None:
                payload["model"] = context.model
                if context.effort is not None:
                    payload["reasoning_effort"] = context.effort
            path = "/ui-api/control/threads"
        else:
            path = f"/ui-api/control/threads/{quote(thread_id, safe='')}/turns"
        control = self._control_context()
        token = control.token
        post = getattr(self._client, "post_control_json", None)
        if not self._has_control_access() or not isinstance(token, str) or not callable(post):
            self._set_status(tr("No connection to a Console-managed Bridge"), error=True)
            return False
        self._send_contexts[key] = context
        self._active_send_key = key
        self._set_status(tr("Sending…"))
        if not post(path, payload, token, key=key):
            if key in self._send_contexts:
                self._send_contexts.pop(key, None)
                self._active_send_key = None
                self._set_status(tr("Could not start the send request"), error=True)
                return False
            return True
        return True

    def stop(self) -> bool:
        if not self._build_state().stop_enabled or self._stop_target is None:
            return False
        thread_id, turn_id = self._stop_target
        request_id = str(uuid4())
        key = f"composer:stop:{request_id}"
        context = StopContext(key, request_id, thread_id, turn_id)
        control = self._control_context()
        token = control.token
        post = getattr(self._client, "post_control_json", None)
        if not self._has_control_access() or not isinstance(token, str) or not callable(post):
            return False
        path = (
            f"/ui-api/control/threads/{quote(thread_id, safe='')}/turns/"
            f"{quote(turn_id, safe='')}/interrupt"
        )
        self._stop_contexts[key] = context
        self._active_stop_key = key
        self._set_status(tr("Sending Stop request…"))
        if not post(path, {"client_request_id": request_id}, token, key=key):
            if key in self._stop_contexts:
                self._stop_contexts.pop(key, None)
                self._active_stop_key = None
                if self._current_thread_id == thread_id and not self._is_new_draft:
                    self._stop_target = None
                    self._stop_target_selection = None
                    self._stop_waiting_for_status = None
                    self._set_status(tr("Stop result is unknown. Refresh Status"), error=True)
                self._request_status(thread_id, confirms_stop=True)
                return False
            return True
        return True

    def _on_composer_success(self, key: str, payload: object) -> None:
        if key == self._capabilities_key:
            self._capabilities_key = None
            self._apply_capabilities(payload)
            return
        send_context = self._send_contexts.pop(key, None)
        if send_context is not None:
            if self._active_send_key == key:
                self._active_send_key = None
            self._complete_send(send_context, payload)
            return
        stop_context = self._stop_contexts.pop(key, None)
        if stop_context is not None:
            if self._active_stop_key == key:
                self._active_stop_key = None
            self._complete_stop(stop_context, payload)

    def _on_composer_failure(self, key: str, category: str) -> None:
        if key == self._capabilities_key:
            self._capabilities_key = None
            self._capabilities_available = False
            self._models.clear()
            self._set_status(tr("Model catalog unavailable; using Default"))
            return
        send_context = self._send_contexts.pop(key, None)
        if send_context is not None:
            if self._active_send_key == key:
                self._active_send_key = None
            self._handle_send_failure(send_context, category)
            return
        stop_context = self._stop_contexts.pop(key, None)
        if stop_context is not None:
            if self._active_stop_key == key:
                self._active_stop_key = None
            if self._current_thread_id == stop_context.thread_id and not self._is_new_draft:
                self._stop_target = None
                self._stop_target_selection = None
                self._stop_waiting_for_status = None
                self._set_status_for_key(
                    f"thread:{stop_context.thread_id}",
                    tr("Stop result is unknown. Status refreshed"),
                    error=True,
                )
            self._request_status(stop_context.thread_id, confirms_stop=True)
            self._publish_state()

    def _complete_send(self, context: SendContext, payload: object) -> None:
        if not isinstance(payload, Mapping):
            self._handle_send_failure(context, "invalid_response")
            return
        thread_id = payload.get("thread_id")
        turn_id = payload.get("turn_id")
        state = payload.get("state")
        if (
            not isinstance(thread_id, str)
            or not thread_id
            or (context.thread_id is not None and thread_id != context.thread_id)
            or not isinstance(turn_id, str)
            or not turn_id
            or not isinstance(state, str)
            or state not in _ACTIVE_STATES | _TERMINAL_STATES
        ):
            self._handle_send_failure(context, "invalid_response")
            return
        self._awaiting_turns[thread_id] = turn_id
        if self._drafts.get(context.draft_key) == context.prompt:
            self._drafts[context.draft_key] = ""
        if self._draft_attachments.get(context.draft_key, ()) == context.attachments:
            self._draft_attachments[context.draft_key] = ()
        if context.thread_id is None:
            if self._current_draft_key == context.draft_key and self._is_new_draft:
                self._pending_create_selection = (thread_id, context.draft_key)
                self._pending_create_notice_shown = False
            self._set_status_for_key(
                context.draft_key, tr("New thread created. Refreshing Threads")
            )
        elif self._current_draft_key == context.draft_key:
            self._set_status_for_key(context.draft_key, tr("Send accepted. Checking turn status"))
        self._refresh_threads()
        if context.thread_id is not None:
            if self._selection_context().thread_id == context.thread_id:
                self._request_selected_status()
            self._request_status(context.thread_id)
        self._publish_state()

    def _complete_stop(self, context: StopContext, payload: object) -> None:
        state = payload.get("state") if isinstance(payload, Mapping) else None
        if (
            not isinstance(payload, Mapping)
            or payload.get("thread_id") != context.thread_id
            or payload.get("turn_id") != context.turn_id
            or not isinstance(state, str)
            or state not in _ACTIVE_STATES | _TERMINAL_STATES
        ):
            if self._current_thread_id == context.thread_id and not self._is_new_draft:
                self._stop_target = None
                self._stop_target_selection = None
                self._stop_waiting_for_status = None
                self._set_status(tr("Stop result is unknown. Refreshing Status"), error=True)
            self._request_status(context.thread_id, confirms_stop=True)
            self._publish_state()
            return
        if self._selection_context().thread_id == context.thread_id:
            if self._current_thread_id == context.thread_id and not self._is_new_draft:
                self._stop_waiting_for_status = (context.thread_id, context.turn_id)
                self._set_status(tr("Stop request accepted. Checking turn status"))
            self._request_selected_status()
        self._request_status(context.thread_id, confirms_stop=True)
        self._publish_state()

    def _handle_send_failure(self, context: SendContext, category: str) -> None:
        validation_messages = {
            "malformed_attachment_list": tr("Check the selected attachments and try again"),
            "too_many_attachments": tr("Select no more than 8 attachments"),
            "attachment_not_absolute": tr("Select files again from an allowed folder"),
            "attachment_missing_or_unavailable": tr("Select an existing file"),
            "attachment_not_regular_file": tr("Select a file instead of a folder"),
            "attachment_outside_allowed_root": tr("Select a file inside an allowed folder"),
            "duplicate_attachment": tr("Remove duplicate attachments"),
            "attachment_too_large": tr("Select a smaller file"),
            "invalid_image_signature": tr("Select a valid PNG or JPEG image"),
            "total_attachment_size_exceeded": tr("Remove attachments or select smaller files"),
            "cwd_not_absolute": tr("Select a working folder using an absolute path"),
            "cwd_parent_traversal": tr("Select a working folder without parent traversal"),
            "cwd_missing_or_unavailable": tr("Select an existing working folder"),
            "cwd_not_directory": tr("Select a working folder instead of a file"),
            "cwd_outside_allowed_root": tr("Select a working folder inside an allowed folder"),
        }
        uncertain = category not in {
            "http_400",
            "http_403",
            "request_error",
            *validation_messages,
        }
        if uncertain:
            self._unknown_sends[context.draft_key] = context
            text = tr("Send result is unknown. Refresh Threads and check history and Activity")
        else:
            text = validation_messages.get(category) or {
                "http_400": (tr("The API rejected the request. Check input, attachments and CWD")),
                "http_403": (
                    tr("Control API authentication rejected. Check the Console-managed Bridge")
                ),
                "request_error": tr("Could not create the send request. Check the input"),
            }.get(category, "送信要求に失敗しました")
        self._set_status_for_key(context.draft_key, text, error=True)
        self._refresh_threads()
        if context.thread_id is not None:
            self._request_status(context.thread_id)
        self._publish_state()

    def _on_json_success(self, key: str, payload: object) -> None:
        if key == "threads" and self._pending_create_selection is not None:
            QTimer.singleShot(0, lambda payload=payload: self._select_created_thread(payload))
            return
        request = self._status_requests.pop(key, None)
        if request is not None:
            if request.bridge_generation != self._control_context().generation:
                return
            current_selection = (
                request.selection_generation is not None
                and request.selection_generation == self._selection_context().generation
                and request.thread_id == self._selection_context().thread_id
                and request.thread_id == self._current_thread_id
                and not self._is_new_draft
            )
            self._apply_status(
                request.thread_id,
                payload,
                current_selection=current_selection,
                fresh_stop_confirmation=request.confirms_stop and current_selection,
            )
            return
        status = self._status_key(key)
        if status is not None:
            if not self._process_selected_status_signals:
                return
            generation, thread_id, current_selection = status
            if current_selection:
                selection = self._selection_context()
                if generation != selection.generation:
                    return
                selected_thread = selection.thread_id
                if not isinstance(selected_thread, str):
                    return
                thread_id = selected_thread
            self._apply_status(thread_id, payload, current_selection=current_selection)

    def _on_json_failure(self, key: str, _message: str) -> None:
        request = self._status_requests.pop(key, None)
        if request is not None:
            if request.bridge_generation != self._control_context().generation:
                return
            self._thread_states.pop(request.thread_id, None)
            current_selection = (
                request.selection_generation is not None
                and request.selection_generation == self._selection_context().generation
                and request.thread_id == self._selection_context().thread_id
                and request.thread_id == self._current_thread_id
                and not self._is_new_draft
            )
            if current_selection:
                self._current_state = None
                self._stop_target = None
                self._stop_target_selection = None
                if request.confirms_stop:
                    self._stop_waiting_for_status = None
                    self._set_status(
                        tr("Stop result is unknown. Check Threads and Activity"),
                        error=True,
                    )
                self._publish_state()
            return
        status = self._status_key(key)
        if status is None:
            return
        if not self._process_selected_status_signals:
            return
        generation, thread_id, current_selection = status
        if current_selection:
            selection = self._selection_context()
            if generation != selection.generation:
                return
            selected_thread = selection.thread_id
            if not isinstance(selected_thread, str):
                return
            thread_id = selected_thread
        self._thread_states.pop(thread_id, None)
        if current_selection and not self._is_new_draft and self._current_thread_id == thread_id:
            self._current_state = None
            self._stop_target = None
            self._stop_target_selection = None
            self._publish_state()

    def apply_selected_status_response(
        self, generation: int, thread_id: str, payload: object
    ) -> bool:
        if not self._is_current_selected_status(generation, thread_id):
            return False
        self._apply_status(
            thread_id,
            payload,
            current_selection=not self._is_new_draft,
        )
        return True

    def apply_selected_status_error(self, generation: int, thread_id: str) -> bool:
        if not self._is_current_selected_status(generation, thread_id):
            return False
        self._thread_states.pop(thread_id, None)
        metadata = self._active_thread_metadata
        if (
            metadata is not None
            and metadata.thread_id == thread_id
            and metadata.selection_generation == generation
        ):
            self._active_thread_metadata = None
        if not self._is_new_draft and self._current_thread_id == thread_id:
            self._current_state = None
            self._stop_target = None
            self._stop_target_selection = None
            self._publish_state()
        return True

    def _is_current_selected_status(self, generation: int, thread_id: str) -> bool:
        return self._selection_context() == SelectionContext(thread_id, generation) and (
            (not self._is_new_draft and self._current_thread_id == thread_id)
            or (self._is_new_draft and self._selection_context().thread_id == thread_id)
        )

    @staticmethod
    def _status_key(key: str) -> tuple[int, str, bool] | None:
        parts = key.split(":", 2)
        if len(parts) == 3 and parts[0] == "selection" and parts[2] == "status":
            try:
                return int(parts[1]), "", True
            except ValueError:
                return None
        return None

    def _apply_status(
        self,
        expected_thread: str,
        payload: object,
        *,
        current_selection: bool,
        fresh_stop_confirmation: bool = False,
    ) -> None:
        if not isinstance(payload, Mapping):
            return
        thread_id = payload.get("thread_id")
        if not isinstance(thread_id, str) or (expected_thread and thread_id != expected_thread):
            return
        metadata = payload.get("thread_metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        model = metadata.get("model") if isinstance(metadata.get("model"), str) else None
        effort = (
            metadata.get("reasoning_effort")
            if isinstance(metadata.get("reasoning_effort"), str)
            else None
        )
        sandbox = (
            metadata.get("sandbox_mode") if isinstance(metadata.get("sandbox_mode"), str) else None
        )
        state = payload.get("state") if isinstance(payload.get("state"), str) else None
        selection = self._selection_context()
        generation = selection.generation
        current_metadata_selection = (
            selection.thread_id == thread_id and self._metadata_selection == (thread_id, generation)
        )
        if current_metadata_selection and (
            (current_selection and self._is_current_metadata_selection(thread_id, generation))
            or self._is_new_draft
        ):
            self._active_thread_metadata = ThreadMetadataSnapshot(
                thread_id,
                generation,
                state,
                model,
                effort,
                sandbox,
            )
        turn_id = payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None
        pending = payload.get("pending_request") is not None
        self._thread_states[thread_id] = (state, turn_id, pending)
        awaiting = self._awaiting_turns.get(thread_id)
        if awaiting is not None and (turn_id == awaiting or state in _TERMINAL_STATES):
            self._awaiting_turns.pop(thread_id, None)
        if current_selection and not self._is_new_draft and self._current_thread_id == thread_id:
            self._current_state = (state, turn_id, pending)
            wait_for_turn = self._stop_waiting_for_status
            if (
                wait_for_turn is not None
                and wait_for_turn[0] == thread_id
                and not fresh_stop_confirmation
            ):
                self._stop_target = None
                self._stop_target_selection = None
                self._publish_state()
                return
            if wait_for_turn is not None and wait_for_turn[0] == thread_id:
                self._stop_waiting_for_status = None
            if state == "in_progress" and turn_id and not pending:
                self._stop_target = (thread_id, turn_id)
                self._stop_target_selection = self._selection_context()
            else:
                self._stop_target = None
                self._stop_target_selection = None
            if pending:
                self._set_status(tr("Approval or input required. Check the Activity pane"))
            elif state == "in_progress":
                self._set_status(tr("Turn is running"))
            elif state in _TERMINAL_STATES:
                self._set_status(tr("Turn has ended"))
            else:
                self._set_status("")
            self._publish_state()

    def _on_activity(self, generation: int, payload: object) -> None:
        if (
            not isinstance(payload, Mapping)
            or not isinstance((thread_id := payload.get("thread_id")), str)
            or thread_id != self._selection_context().thread_id
        ):
            return
        draft_observation = self._is_new_draft
        if not draft_observation and self._current_thread_id != thread_id:
            return
        if self._activity_is_current is not None:
            if not self._activity_is_current(generation, payload):
                return
        elif generation != self._selection_context().generation:
            return
        if draft_observation:
            self._remember_activity_during_new_draft(thread_id, payload)
            return
        activity_type = payload.get("type")
        status = payload.get("status")
        turn_id = payload.get("turn_id")
        if not isinstance(activity_type, str):
            return
        if activity_type == "turn_started" and isinstance(turn_id, str) and turn_id:
            self._current_state = ("in_progress", turn_id, False)
            self._thread_states[thread_id] = self._current_state
            waiting = self._stop_waiting_for_status
            if waiting == (thread_id, turn_id):
                self._stop_target = None
                self._stop_target_selection = None
            else:
                self._stop_target = (thread_id, turn_id)
                self._stop_target_selection = self._selection_context()
                if waiting is not None and waiting[0] == thread_id:
                    self._stop_waiting_for_status = None
            self._awaiting_turns.pop(thread_id, None)
            if self._stop_target is not None:
                self._set_status(tr("Turn is running"))
        elif (
            activity_type in {"turn_completed", "turn_failed", "turn_interrupted"}
            and isinstance(status, str)
            and status in _TERMINAL_STATES
            and isinstance(turn_id, str)
        ):
            current_state = self._current_state
            if (
                current_state is not None
                and current_state[0] not in _TERMINAL_STATES
                and isinstance(current_state[1], str)
                and current_state[1] != turn_id
            ):
                self._publish_state()
                return
            waiting = self._stop_waiting_for_status
            if waiting is not None and waiting != (thread_id, turn_id):
                self._publish_state()
                return
            self._current_state = (str(status), turn_id, False)
            self._thread_states[thread_id] = self._current_state
            self._stop_target = None
            self._stop_target_selection = None
            self._stop_waiting_for_status = None
            if self._awaiting_turns.get(thread_id) == turn_id:
                self._awaiting_turns.pop(thread_id, None)
            self._set_status(tr("Turn has ended"))
        elif (
            activity_type in {"approval_requested", "user_input_requested"}
            and status == "requested"
        ):
            state = "needs_approval" if activity_type == "approval_requested" else "needs_input"
            self._current_state = (
                state,
                turn_id if isinstance(turn_id, str) else None,
                True,
            )
            self._thread_states[thread_id] = self._current_state
            self._stop_target = None
            self._stop_target_selection = None
            self._set_status(tr("Approval or input required. Check the Activity pane"))
        self._publish_state()

    def _remember_activity_during_new_draft(
        self, thread_id: str, payload: Mapping[str, object]
    ) -> None:
        activity_type = payload.get("type")
        status = payload.get("status")
        turn_id = payload.get("turn_id")
        current_state = self._thread_states.get(thread_id)
        if activity_type == "turn_started" and isinstance(turn_id, str) and turn_id:
            self._thread_states[thread_id] = ("in_progress", turn_id, False)
            self._awaiting_turns.pop(thread_id, None)
        elif (
            activity_type in {"turn_completed", "turn_failed", "turn_interrupted"}
            and isinstance(status, str)
            and status in _TERMINAL_STATES
            and isinstance(turn_id, str)
        ):
            if (
                current_state is not None
                and current_state[0] not in _TERMINAL_STATES
                and isinstance(current_state[1], str)
                and current_state[1] != turn_id
            ):
                return
            self._thread_states[thread_id] = (status, turn_id, False)
            if self._awaiting_turns.get(thread_id) == turn_id:
                self._awaiting_turns.pop(thread_id, None)
        elif (
            activity_type in {"approval_requested", "user_input_requested"}
            and status == "requested"
        ):
            state = "needs_approval" if activity_type == "approval_requested" else "needs_input"
            self._thread_states[thread_id] = (
                state,
                turn_id if isinstance(turn_id, str) else None,
                True,
            )
        else:
            return
        self._publish_state()

    def _refresh_threads(self) -> None:
        self._refresh_threads_callback()

    def _request_selected_status(self) -> None:
        self._refresh_selected_status_callback()

    def _request_status(self, thread_id: str, *, confirms_stop: bool = False) -> None:
        getter = getattr(self._client, "get_json", None)
        if not callable(getter):
            return
        self._status_request_sequence += 1
        key = f"composer:refresh-status:{self._status_request_sequence}"
        selection = self._selection_context()
        selected = selection.thread_id == thread_id
        generation = selection.generation if selected else None
        self._status_requests[key] = StatusRequestContext(
            thread_id,
            generation if isinstance(generation, int) else None,
            self._control_context().generation,
            confirms_stop,
        )
        if not getter(
            f"/ui-api/threads/{quote(thread_id, safe='')}/status",
            key=key,
            query={"activity_limit": 50},
        ):
            self._status_requests.pop(key, None)

    def _select_created_thread(self, payload: object) -> None:
        pending = self._pending_create_selection
        if pending is None:
            return
        thread_id, draft_key = pending
        if not self._is_new_draft or self._current_draft_key != draft_key:
            self._pending_create_selection = None
            self._pending_create_notice_shown = False
            return
        if self._request_thread_selection(thread_id):
            self._pending_create_selection = None
            self._pending_create_notice_shown = False
        elif not self._pending_create_notice_shown:
            self._pending_create_notice_shown = True
            self._set_status(
                tr("Thread not found in the list. Refresh Threads"),
                error=True,
            )
        self._publish_state()

    def _set_status_for_key(self, key: str, text: str, *, error: bool = False) -> None:
        self._status_messages[key] = (text, error)
        if key == self._current_draft_key:
            self._publish_state()
