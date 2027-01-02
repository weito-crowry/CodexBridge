from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from time import monotonic
from typing import Any, Protocol, cast
from urllib.parse import quote, unquote
from uuid import uuid4

from PySide6.QtCore import QObject, QUrl, QUrlQuery, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from ..models import ApprovalDecision, RequestId
from ..observability import ObservabilityLogger, workflow_ui_route_template
from .sse import SseParser, SseProtocolError, parse_activity_event
from .thread_list_diagnostics import log_thread_list_diagnostic

_MAX_CONTROL_RESPONSE_BYTES = 4 * 1024
_MAX_WORKFLOW_LIST_RESPONSE_BYTES = 64 * 1024
_MAX_WORKFLOW_DETAIL_RESPONSE_BYTES = 4 * 1024
_MAX_WORKFLOW_RESULT_RESPONSE_BYTES = 64 * 1024
_MAX_WORKFLOW_TASKS_RESPONSE_BYTES = 256 * 1024
_MAX_WORKFLOW_TASK_EVENTS_RESPONSE_BYTES = 128 * 1024
_MAX_WORKFLOW_REQUEST_BYTES = 128 * 1024
_MAX_WORKFLOW_DEFINITION_RESPONSE_BYTES = 1024 * 1024
_MAX_WORKFLOW_DEBUG_RESPONSE_BYTES = 1_100_000
_MAX_WORKFLOW_DEFINITION_CURSOR_LENGTH = 512
_WORKFLOW_GET_TRANSFER_TIMEOUT_MS = 10_000
_WORKFLOW_POST_TRANSFER_TIMEOUT_MS = 25_000
_WORKFLOW_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_WORKFLOW_DEFINITION_ETAG = re.compile(r'"workflow-definition-v[12]-[0-9a-f]{64}"\Z', re.ASCII)
_APPROVAL_DECISIONS = frozenset({"accept", "acceptForSession", "decline", "cancel"})
_COMPOSER_VALIDATION_CATEGORIES = frozenset(
    {
        "malformed_attachment_list",
        "too_many_attachments",
        "attachment_not_absolute",
        "attachment_missing_or_unavailable",
        "attachment_not_regular_file",
        "attachment_outside_allowed_root",
        "duplicate_attachment",
        "attachment_too_large",
        "invalid_image_signature",
        "total_attachment_size_exceeded",
        "cwd_not_absolute",
        "cwd_parent_traversal",
        "cwd_missing_or_unavailable",
        "cwd_not_directory",
        "cwd_outside_allowed_root",
    }
)


class ApiClientError(RuntimeError):
    """A bounded user-safe API client error."""


class NetworkManagerLike(Protocol):
    def get(self, request: QNetworkRequest) -> Any: ...

    def post(self, request: QNetworkRequest, body: bytes) -> Any: ...

    def put(self, request: QNetworkRequest, body: bytes) -> Any: ...


@dataclass(frozen=True)
class _WorkflowRequestObservation:
    request_id: str
    route_template: str
    method: str
    started_at: float
    definition_id_fingerprint: str | None = None
    expected_version: int | None = None
    if_match_version: str | None = None


@dataclass(frozen=True, slots=True)
class _ThreadListRequestObservation:
    request_id: str
    list_kind: str
    running_only: bool
    query_limit: int | None
    cursor_present: bool
    started_at: float


def parse_json_reply(status_code: int, body: bytes) -> object:
    if status_code == 404:
        raise ApiClientError("Thread not found")
    if not 200 <= status_code <= 299:
        raise ApiClientError("Request failed")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise ApiClientError("Invalid response") from exc


class ApiClient(QObject):
    """Non-blocking GET client for the fixed-loopback UI API."""

    json_succeeded = Signal(str, object)
    json_failed = Signal(str, str)
    activity_received = Signal(int, object)
    stream_state_changed = Signal(int, str)
    global_activity_received = Signal(int, object)
    global_stream_state_changed = Signal(int, str)
    control_succeeded = Signal(str)
    control_failed = Signal(str, str)
    composer_json_succeeded = Signal(str, object)
    composer_json_failed = Signal(str, str)
    workflow_succeeded = Signal(str, int, object)
    workflow_failed = Signal(str, int, str)

    def __init__(
        self,
        base_url: str,
        parent: QObject | None = None,
        *,
        manager: NetworkManagerLike | None = None,
        observer: ObservabilityLogger | None = None,
    ) -> None:
        super().__init__(parent)
        if not base_url.startswith("http://127.0.0.1:"):
            raise ValueError("console API base URL must use fixed loopback")
        self._base_url = base_url.rstrip("/")
        self._manager: NetworkManagerLike = manager or QNetworkAccessManager(self)
        self._observer = observer
        self._json_replies: dict[str, Any] = {}
        self._control_replies: dict[str, Any] = {}
        self._control_response_sizes: dict[str, int] = {}
        self._control_response_bodies: dict[str, bytearray] = {}
        self._control_kinds: dict[str, str] = {}
        self._composer_replies: dict[str, Any] = {}
        self._private_control_replies: set[str] = set()
        self._workflow_replies: dict[str, Any] = {}
        self._workflow_response_sizes: dict[str, int] = {}
        self._workflow_response_bodies: dict[str, bytearray] = {}
        self._workflow_response_limits: dict[str, int] = {}
        self._workflow_success_statuses: dict[str, frozenset[int]] = {}
        self._workflow_http_status_errors: set[str] = set()
        self._workflow_request_observations: dict[str, _WorkflowRequestObservation] = {}
        self._thread_list_observations: dict[int, _ThreadListRequestObservation] = {}
        self._stream_reply: Any | None = None
        self._stream_generation: int | None = None
        self._stream_parser: SseParser | None = None
        self._stream_connected = False
        self._global_stream_reply: Any | None = None
        self._global_stream_generation: int | None = None
        self._global_stream_parser: SseParser | None = None
        self._global_stream_connected = False

    def _url(self, path: str, query: Mapping[str, object] | None = None) -> QUrl:
        if not path.startswith("/") or "://" in path:
            raise ValueError("API path must be relative")
        url = QUrl(f"{self._base_url}{path}")
        if query:
            query_items = QUrlQuery()
            for key, value in query.items():
                if value is not None:
                    serialized_value = (
                        ("true" if value else "false") if isinstance(value, bool) else str(value)
                    )
                    query_items.addQueryItem(str(key), serialized_value)
            url.setQuery(query_items)
        return url

    @staticmethod
    def _request(url: QUrl) -> QNetworkRequest:
        request = QNetworkRequest(url)
        request.setRawHeader(b"Accept", b"application/json")
        return request

    @staticmethod
    def _status(reply: Any) -> int:
        value = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        return int(value) if isinstance(value, int) else 0

    @staticmethod
    def _has_network_error(reply: Any) -> bool:
        try:
            error = reply.error()
            error_value = getattr(error, "value", error)
            return bool(error_value != QNetworkReply.NetworkError.NoError.value)
        except (AttributeError, TypeError):
            return False

    def get_json(
        self,
        path: str,
        *,
        key: str,
        query: Mapping[str, object] | None = None,
        diagnostic_request_id: str | None = None,
    ) -> bool:
        observation = self._thread_list_observation(
            path,
            key=key,
            query=query,
            request_id=diagnostic_request_id,
        )
        if key in self._json_replies:
            if observation is not None:
                self._log_thread_list_request(
                    "http.discarded", observation, reason_code="duplicate_key"
                )
            return False
        if observation is None:
            reply = self._manager.get(self._request(self._url(path, query)))
        else:
            try:
                reply = self._manager.get(self._request(self._url(path, query)))
            except Exception:
                self._log_thread_list_request(
                    "http.failed", observation, reason_code="request_error"
                )
                raise
        self._json_replies[key] = reply
        if observation is not None:
            self._thread_list_observations[id(reply)] = observation
            self._log_thread_list_request("http.request", observation)
        reply.finished.connect(lambda key=key, reply=reply: self._finish_json(key, reply))
        return True

    def post_json(
        self,
        path: str,
        payload: Mapping[str, object],
        *,
        key: str,
    ) -> bool:
        if key in self._json_replies:
            return False
        try:
            request = self._request(self._url(path))
            request.setRawHeader(b"Content-Type", b"application/json")
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            reply = self._manager.post(request, body)
        except (UnicodeEncodeError, TypeError, ValueError):
            self.json_failed.emit(key, "Request failed")
            return False
        self._json_replies[key] = reply
        reply.finished.connect(lambda key=key, reply=reply: self._finish_json(key, reply))
        return True

    def _finish_json(self, key: str, reply: Any) -> None:
        observation = self._thread_list_observations.pop(id(reply), None)
        active_reply = self._json_replies.get(key)
        if active_reply is None or active_reply is not reply:
            if observation is not None:
                self._log_thread_list_request(
                    "http.discarded", observation, reason_code="stale_reply"
                )
            return
        self._json_replies.pop(key, None)
        try:
            status = self._status(reply)
            if self._has_network_error(reply):
                if observation is not None:
                    self._log_thread_list_request(
                        "http.failed",
                        observation,
                        status=status,
                        reason_code="network_error",
                    )
                raise ApiClientError("Bridge unavailable")
            payload = parse_json_reply(status, bytes(reply.readAll()))
        except ApiClientError as exc:
            if observation is not None and not self._has_network_error(reply):
                reason_code = "invalid_response" if str(exc) == "Invalid response" else "http_error"
                self._log_thread_list_request(
                    "http.failed",
                    observation,
                    status=status,
                    reason_code=reason_code,
                )
            self.json_failed.emit(key, str(exc))
        else:
            if observation is not None:
                self._log_thread_list_response(observation, status, payload)
            self.json_succeeded.emit(key, payload)
        finally:
            reply.deleteLater()

    @staticmethod
    def _thread_list_observation(
        path: str,
        *,
        key: str,
        query: Mapping[str, object] | None,
        request_id: str | None,
    ) -> _ThreadListRequestObservation | None:
        if path != "/ui-api/threads" or request_id is None:
            return None
        list_kinds = {"threads": "normal", "active-threads": "active", "threads-more": "more"}
        list_kind = list_kinds.get(key)
        if list_kind is None:
            return None
        limit = query.get("limit") if query is not None else None
        return _ThreadListRequestObservation(
            request_id=request_id,
            list_kind=list_kind,
            running_only=query is not None and query.get("running_only") is True,
            query_limit=limit if isinstance(limit, int) and not isinstance(limit, bool) else None,
            cursor_present=query is not None and isinstance(query.get("cursor"), str),
            started_at=monotonic(),
        )

    def _log_thread_list_request(
        self,
        phase: str,
        observation: _ThreadListRequestObservation,
        *,
        status: int | None = None,
        reason_code: str | None = None,
    ) -> None:
        log_thread_list_diagnostic(
            phase,
            observer=self._observer,
            request_id=observation.request_id,
            path="/ui-api/threads",
            list_kind=observation.list_kind,
            running_only=observation.running_only,
            query_limit=observation.query_limit,
            cursor_present=observation.cursor_present,
            status=status,
            duration_ms=max(0.0, (monotonic() - observation.started_at) * 1000.0),
            reason_code=reason_code,
        )

    def _log_thread_list_response(
        self,
        observation: _ThreadListRequestObservation,
        status: int,
        payload: object,
    ) -> None:
        rows = payload.get("threads") if isinstance(payload, Mapping) else None
        row_list = rows if isinstance(rows, list) else []
        fields: dict[str, object] = {
            "row_count": len(row_list),
        }
        if observation.list_kind == "active":
            active_rows: list[dict[str, str]] = []
            for row in row_list:
                if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
                    continue
                current_execution = row.get("current_execution")
                turn_id = (
                    current_execution.get("turn_id")
                    if isinstance(current_execution, Mapping)
                    else None
                )
                state = (
                    current_execution.get("state")
                    if isinstance(current_execution, Mapping)
                    else None
                )
                active_row = {"thread_id": row["id"]}
                if isinstance(turn_id, str):
                    active_row["turn_id"] = turn_id
                if isinstance(state, str):
                    active_row["state"] = state
                active_rows.append(active_row)
            fields["active_rows"] = tuple(active_rows)
        else:
            fields["thread_ids"] = tuple(
                row["id"]
                for row in row_list
                if isinstance(row, Mapping) and isinstance(row.get("id"), str)
            )
        log_thread_list_diagnostic(
            "http.response",
            observer=self._observer,
            request_id=observation.request_id,
            path="/ui-api/threads",
            list_kind=observation.list_kind,
            running_only=observation.running_only,
            query_limit=observation.query_limit,
            cursor_present=observation.cursor_present,
            status=status,
            duration_ms=max(0.0, (monotonic() - observation.started_at) * 1000.0),
            **fields,
        )

    def get_control_json(self, path: str, token: str, *, key: str) -> bool:
        if key in self._composer_replies:
            return False
        try:
            request = self._request(self._control_url(path))
            request.setRawHeader(b"Authorization", f"Bearer {token}".encode("ascii"))
            reply = self._manager.get(request)
        except (UnicodeEncodeError, TypeError, ValueError):
            self.composer_json_failed.emit(key, "request_error")
            return False
        self._composer_replies[key] = reply
        reply.finished.connect(lambda key=key, reply=reply: self._finish_composer_json(key, reply))
        return True

    def post_control_json(
        self,
        path: str,
        payload: Mapping[str, object],
        token: str,
        *,
        key: str,
    ) -> bool:
        if key in self._composer_replies:
            return False
        try:
            request = self._request(self._control_url(path))
            request.setRawHeader(b"Authorization", f"Bearer {token}".encode("ascii"))
            request.setRawHeader(b"Content-Type", b"application/json")
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            reply = self._manager.post(request, body)
        except (UnicodeEncodeError, TypeError, ValueError):
            self.composer_json_failed.emit(key, "request_error")
            return False
        self._composer_replies[key] = reply
        if path.startswith("/ui-api/control/account/auth/"):
            self._private_control_replies.add(key)
        reply.finished.connect(lambda key=key, reply=reply: self._finish_composer_json(key, reply))
        return True

    def _control_url(self, path: str) -> QUrl:
        if not path.startswith("/ui-api/control/"):
            raise ValueError("control API path is required")
        return self._url(path)

    def get_control_workflows(
        self,
        token: str,
        *,
        key: str,
        definition_id: str | None = None,
        revision: int | None = None,
        unassigned: bool = False,
    ) -> bool:
        if (
            (definition_id is None) != (revision is None)
            or (
                definition_id is not None
                and (
                    self._workflow_path_id(definition_id) is None
                    or type(revision) is not int
                    or revision < 1
                )
            )
            or (type(unassigned) is not bool)
            or (unassigned and definition_id is not None)
        ):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        query: dict[str, object] = {"limit": 50}
        if definition_id is not None:
            query.update({"definition_id": definition_id, "revision": revision})
        elif unassigned:
            query["unassigned"] = "true"
        return self._start_workflow_request(
            "GET",
            self._url("/ui-api/control/workflows-summary", query),
            token,
            key=key,
            response_limit=_MAX_WORKFLOW_LIST_RESPONSE_BYTES,
            success_statuses=frozenset({200}),
            preserve_http_status=True,
        )

    def get_control_allowed_roots(self, token: str, *, key: str) -> bool:
        return self._start_workflow_request(
            "GET",
            self._url("/ui-api/control/allowed-roots"),
            token,
            key=key,
            response_limit=64 * 1024,
            success_statuses=frozenset({200}),
            preserve_http_status=True,
        )

    def add_control_allowed_root(
        self,
        path: str,
        persistence: str,
        token: str,
        *,
        key: str,
    ) -> bool:
        if persistence not in {"temporary", "permanent"} or not path.strip():
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        try:
            body = json.dumps(
                {"path": path, "persistence": persistence}, separators=(",", ":")
            ).encode("utf-8")
        except (UnicodeEncodeError, TypeError, ValueError):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        if len(body) > 4_096:
            self.workflow_failed.emit(key, 0, "request_too_large")
            return False
        return self._start_workflow_request(
            "POST",
            self._url("/ui-api/control/allowed-roots"),
            token,
            key=key,
            response_limit=64 * 1024,
            success_statuses=frozenset({200}),
            preserve_http_status=True,
            body=body,
        )

    def get_control_workflow_detail(self, workflow_id: str, token: str, *, key: str) -> bool:
        safe_id = self._workflow_path_id(workflow_id)
        if safe_id is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_request(
            "GET",
            self._url(f"/ui-api/control/workflows/{safe_id}"),
            token,
            key=key,
            response_limit=_MAX_WORKFLOW_DETAIL_RESPONSE_BYTES,
            success_statuses=frozenset({200}),
        )

    def get_control_workflow_result(self, workflow_id: str, token: str, *, key: str) -> bool:
        safe_id = self._workflow_path_id(workflow_id)
        if safe_id is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_request(
            "GET",
            self._url(f"/ui-api/control/workflows/{safe_id}/result"),
            token,
            key=key,
            response_limit=_MAX_WORKFLOW_RESULT_RESPONSE_BYTES,
            success_statuses=frozenset({200, 202}),
        )

    def get_control_workflow_tasks(
        self,
        workflow_id: str,
        token: str,
        *,
        key: str,
        projection_version: int = 1,
    ) -> bool:
        safe_id = self._workflow_path_id(workflow_id)
        if (
            safe_id is None
            or type(projection_version) is not int
            or projection_version not in {1, 2}
        ):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_request(
            "GET",
            self._url(
                f"/ui-api/control/workflows/{safe_id}/tasks",
                {"projection_version": 2} if projection_version == 2 else None,
            ),
            token,
            key=key,
            response_limit=_MAX_WORKFLOW_TASKS_RESPONSE_BYTES,
            success_statuses=frozenset({200}),
            preserve_http_status=projection_version == 2,
        )

    def get_control_workflow_task_events(
        self,
        workflow_id: str,
        token: str,
        after_id: int = 0,
        limit: int = 100,
        *,
        key: str,
        projection_version: int = 1,
    ) -> bool:
        safe_id = self._workflow_path_id(workflow_id)
        if (
            safe_id is None
            or type(after_id) is not int
            or not 0 <= after_id <= 2**63 - 1
            or type(limit) is not int
            or not 1 <= limit <= 100
            or type(projection_version) is not int
            or projection_version not in {1, 2}
        ):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_request(
            "GET",
            self._url(
                f"/ui-api/control/workflows/{safe_id}/task-events",
                {
                    "after_id": after_id,
                    "limit": limit,
                    **({"projection_version": 2} if projection_version == 2 else {}),
                },
            ),
            token,
            key=key,
            response_limit=_MAX_WORKFLOW_TASK_EVENTS_RESPONSE_BYTES,
            success_statuses=frozenset({200}),
            preserve_http_status=projection_version == 2,
        )

    def get_control_workflow_definition_graph(
        self,
        definition_id: str,
        revision: int,
        token: str,
        *,
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if safe_id is None or type(revision) is not int or revision < 1:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "GET",
            self._url(
                f"/ui-api/control/workflow-definitions/{safe_id}/graph",
                {"revision": revision},
            ),
            token,
            key=key,
            success_statuses=frozenset({200}),
        )

    def get_control_workflow_definitions(
        self,
        token: str,
        *,
        key: str,
        cursor: str | None = None,
        limit: int = 50,
        project_id: str | None = None,
        unassigned: bool = False,
    ) -> bool:
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or (
                cursor is not None
                and (not cursor or len(cursor) > _MAX_WORKFLOW_DEFINITION_CURSOR_LENGTH)
            )
            or (project_id is not None and (not isinstance(project_id, str) or not project_id))
            or type(unassigned) is not bool
            or (unassigned and project_id is not None)
        ):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "GET",
            self._url(
                "/ui-api/control/workflow-definitions-summary",
                {
                    "limit": limit,
                    "cursor": cursor,
                    **({"project_id": project_id} if project_id is not None else {}),
                    **({"unassigned": "true"} if unassigned else {}),
                },
            ),
            token,
            key=key,
            success_statuses=frozenset({200}),
        )

    def get_control_workflow_definition(
        self,
        definition_id: str,
        token: str,
        *,
        key: str,
        revision: int | None = None,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if safe_id is None or (
            revision is not None and (type(revision) is not int or revision < 1)
        ):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        suffix = "" if revision is None else f"/revisions/{revision}"
        return self._start_workflow_definition_request(
            "GET",
            self._url(f"/ui-api/control/workflow-definitions/{safe_id}{suffix}"),
            token,
            key=key,
            success_statuses=frozenset({200}),
        )

    def get_control_workflow_definition_layout(
        self,
        definition_id: str,
        revision: int,
        token: str,
        *,
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if safe_id is None or type(revision) is not int or revision < 1:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "GET",
            self._url(
                f"/ui-api/control/workflow-definitions/{safe_id}/revisions/{revision}/layout"
            ),
            token,
            key=key,
            success_statuses=frozenset({200}),
        )

    def get_control_workflow_definition_layout_revision(
        self,
        definition_id: str,
        revision: int,
        layout_revision: int,
        token: str,
        *,
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if (
            safe_id is None
            or type(revision) is not int
            or revision < 1
            or type(layout_revision) is not int
            or layout_revision < 0
        ):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "GET",
            self._url(
                f"/ui-api/control/workflow-definitions/{safe_id}/revisions/{revision}/"
                f"layouts/{layout_revision}"
            ),
            token,
            key=key,
            success_statuses=frozenset({200}),
        )

    def put_control_workflow_definition_layout(
        self,
        definition_id: str,
        revision: int,
        token: str,
        *,
        expected_layout_revision: int,
        layout: Mapping[str, object],
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if (
            safe_id is None
            or type(revision) is not int
            or revision < 1
            or type(expected_layout_revision) is not int
            or expected_layout_revision < 0
            or not isinstance(layout, Mapping)
        ):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "PUT",
            self._url(
                f"/ui-api/control/workflow-definitions/{safe_id}/revisions/{revision}/layout"
            ),
            token,
            key=key,
            payload={"expected_layout_revision": expected_layout_revision, "layout": layout},
            success_statuses=frozenset({200}),
        )

    def get_control_workflow_definition_flow_direction(
        self,
        definition_id: str,
        token: str,
        *,
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if safe_id is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "GET",
            self._url(f"/ui-api/control/workflow-definitions/{safe_id}/flow-direction"),
            token,
            key=key,
            success_statuses=frozenset({200}),
        )

    def put_control_workflow_definition_flow_direction(
        self,
        definition_id: str,
        token: str,
        *,
        expected_version: int,
        flow_direction: str,
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if (
            safe_id is None
            or type(expected_version) is not int
            or expected_version < 0
            or not isinstance(flow_direction, str)
            or flow_direction not in {"top_to_bottom", "left_to_right", "right_to_left"}
        ):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "PUT",
            self._url(f"/ui-api/control/workflow-definitions/{safe_id}/flow-direction"),
            token,
            key=key,
            payload={"expected_version": expected_version, "flow_direction": flow_direction},
            success_statuses=frozenset({200}),
        )

    def update_control_workflow_definition_metadata(
        self,
        definition_id: str,
        token: str,
        payload: Mapping[str, object],
        *,
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if safe_id is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "PATCH",
            self._url(f"/ui-api/control/workflow-definitions/{safe_id}/metadata"),
            token,
            key=key,
            payload=payload,
            success_statuses=frozenset({200}),
        )

    def post_workflow_debug(
        self, operation: str, token: str, payload: Mapping[str, object], *, key: str
    ) -> bool:
        if operation not in {
            "invocations",
            "inspect",
            "profiles",
            "profile",
            "profile_metadata",
            "save",
            "preview",
            "reparse",
            "start",
        }:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "POST",
            self._url(f"/ui-api/control/workflow-debug/{operation}"),
            token,
            key=key,
            payload=payload,
            success_statuses=frozenset({200}),
        )

    def get_control_workflow_debug_state(
        self,
        run_id: str,
        token: str,
        *,
        key: str,
        execution_id: str | None = None,
    ) -> bool:
        path = self._control_workflow_debug_path(run_id, execution_id)
        if path is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "GET",
            self._url(path),
            token,
            key=key,
            success_statuses=frozenset({200}),
            response_limit=_MAX_WORKFLOW_DEBUG_RESPONSE_BYTES,
        )

    def post_control_workflow_debug(
        self,
        run_id: str,
        operation: str,
        token: str,
        payload: Mapping[str, object],
        *,
        key: str,
        execution_id: str | None = None,
    ) -> bool:
        if operation not in {"breakpoints", "commands", "inspect", "preview"}:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        path = self._control_workflow_debug_path(run_id, execution_id)
        if path is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "POST",
            self._url(f"{path}/{operation}"),
            token,
            key=key,
            payload=payload,
            success_statuses=frozenset({200}),
            response_limit=_MAX_WORKFLOW_DEBUG_RESPONSE_BYTES,
        )

    def patch_control_workflow_debug_breakpoint(
        self,
        run_id: str,
        breakpoint_id: str,
        token: str,
        payload: Mapping[str, object],
        *,
        key: str,
        execution_id: str | None = None,
    ) -> bool:
        path = self._control_workflow_debug_path(run_id, execution_id)
        safe_breakpoint_id = self._workflow_path_id(breakpoint_id)
        if path is None or safe_breakpoint_id is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "PATCH",
            self._url(f"{path}/breakpoints/{safe_breakpoint_id}"),
            token,
            key=key,
            payload=payload,
            success_statuses=frozenset({200}),
            response_limit=_MAX_WORKFLOW_DEBUG_RESPONSE_BYTES,
        )

    def delete_control_workflow_debug_breakpoint(
        self,
        run_id: str,
        breakpoint_id: str,
        token: str,
        payload: Mapping[str, object],
        *,
        key: str,
        execution_id: str | None = None,
    ) -> bool:
        path = self._control_workflow_debug_path(run_id, execution_id)
        safe_breakpoint_id = self._workflow_path_id(breakpoint_id)
        if path is None or safe_breakpoint_id is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "DELETE",
            self._url(f"{path}/breakpoints/{safe_breakpoint_id}"),
            token,
            key=key,
            payload=payload,
            success_statuses=frozenset({200}),
            response_limit=_MAX_WORKFLOW_DEBUG_RESPONSE_BYTES,
        )

    @classmethod
    def _control_workflow_debug_path(cls, run_id: str, execution_id: str | None) -> str | None:
        safe_run_id = cls._workflow_path_id(run_id)
        if safe_run_id is None:
            return None
        path = f"/ui-api/control/workflow-runs/{safe_run_id}/debug"
        if execution_id is None:
            return path
        safe_execution_id = cls._workflow_path_id(execution_id)
        if safe_execution_id is None:
            return None
        return f"{path}/executions/{safe_execution_id}"

    def validate_control_workflow_definition(
        self,
        token: str,
        payload: Mapping[str, object],
        *,
        key: str,
    ) -> bool:
        return self._start_workflow_definition_request(
            "POST",
            self._url("/ui-api/control/workflow-definitions/validate"),
            token,
            key=key,
            payload=payload,
            success_statuses=frozenset({200}),
        )

    def create_control_workflow_definition(
        self,
        token: str,
        payload: Mapping[str, object],
        *,
        key: str,
    ) -> bool:
        return self._start_workflow_definition_request(
            "POST",
            self._url("/ui-api/control/workflow-definitions"),
            token,
            key=key,
            payload=payload,
            success_statuses=frozenset({200, 201}),
        )

    def update_control_workflow_definition(
        self,
        definition_id: str,
        token: str,
        payload: Mapping[str, object],
        *,
        etag: str,
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if safe_id is None or not _WORKFLOW_DEFINITION_ETAG.fullmatch(etag):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "PUT",
            self._url(f"/ui-api/control/workflow-definitions/{safe_id}"),
            token,
            key=key,
            payload=payload,
            if_match=etag,
            success_statuses=frozenset({200, 201}),
        )

    def post_control_saved_workflow(
        self,
        definition_id: str,
        token: str,
        payload: Mapping[str, object],
        *,
        key: str,
    ) -> bool:
        safe_id = self._workflow_path_id(definition_id)
        if safe_id is None:
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._start_workflow_definition_request(
            "POST",
            self._url(f"/ui-api/control/workflow-definitions/{safe_id}/runs"),
            token,
            key=key,
            payload=payload,
            success_statuses=frozenset({202}),
        )

    def _start_workflow_definition_request(
        self,
        method: str,
        url: QUrl,
        token: str,
        *,
        key: str,
        success_statuses: frozenset[int],
        payload: Mapping[str, object] | None = None,
        if_match: str | None = None,
        response_limit: int = _MAX_WORKFLOW_DEFINITION_RESPONSE_BYTES,
    ) -> bool:
        if key in self._workflow_replies:
            return False
        body: bytes | None = None
        if payload is not None:
            if not isinstance(payload, Mapping):
                self.workflow_failed.emit(key, 0, "invalid_request")
                return False
            try:
                body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
                    "utf-8"
                )
            except (UnicodeEncodeError, TypeError, ValueError, RecursionError):
                self.workflow_failed.emit(key, 0, "invalid_request")
                return False
            if len(body) > _MAX_WORKFLOW_REQUEST_BYTES:
                self.workflow_failed.emit(key, 0, "request_too_large")
                return False
        observation = self._new_workflow_request_observation(
            method, url, payload=payload, if_match=if_match
        )
        request = self._request(url)
        try:
            self._add_workflow_headers(
                request,
                token,
                json_body=body is not None,
                request_id=None if observation is None else observation.request_id,
                transfer_timeout_ms=(
                    _WORKFLOW_GET_TRANSFER_TIMEOUT_MS
                    if method == "GET"
                    else _WORKFLOW_POST_TRANSFER_TIMEOUT_MS
                ),
            )
            if if_match is not None:
                request.setRawHeader(b"If-Match", if_match.encode("ascii"))
            self._log_workflow_request_started(observation)
            if method == "GET":
                reply = self._manager.get(request)
            elif method == "POST":
                reply = self._manager.post(request, body or b"")
            elif method == "PUT":
                put = getattr(self._manager, "put", None)
                if not callable(put):
                    raise ValueError("PUT is unavailable")
                reply = put(request, body or b"")
            elif method == "PATCH":
                patch = getattr(self._manager, "sendCustomRequest", None)
                if not callable(patch):
                    raise ValueError("PATCH is unavailable")
                reply = patch(request, b"PATCH", body or b"")
            elif method == "DELETE":
                delete = getattr(self._manager, "sendCustomRequest", None)
                if not callable(delete):
                    raise ValueError("DELETE is unavailable")
                reply = delete(request, b"DELETE", body or b"")
            else:
                raise ValueError("unsupported workflow definition method")
        except (UnicodeEncodeError, TypeError, ValueError):
            self._log_workflow_request(observation, status=0, error_kind="request_error")
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._track_workflow_reply(
            reply,
            key=key,
            response_limit=response_limit,
            success_statuses=success_statuses,
            preserve_http_status=True,
            observation=observation,
        )

    @staticmethod
    def _workflow_path_id(workflow_id: object) -> str | None:
        if (
            not isinstance(workflow_id, str)
            or not workflow_id
            or len(workflow_id) > 256
            or workflow_id in {".", ".."}
            or any(character in workflow_id for character in "/\\?#")
        ):
            return None
        return quote(workflow_id, safe="")

    def _new_workflow_request_observation(
        self,
        method: str,
        url: QUrl,
        *,
        payload: Mapping[str, object] | None = None,
        if_match: str | None = None,
    ) -> _WorkflowRequestObservation | None:
        route_template = workflow_ui_route_template(url.path(), method)
        if route_template is None:
            return None
        definition_id_fingerprint: str | None = None
        if route_template.startswith("/ui-api/control/workflow-definitions/{definition_id}"):
            path_marker = "/ui-api/control/workflow-definitions/"
            encoded_id = url.path().partition(path_marker)[2].partition("/")[0]
            definition_id = unquote(encoded_id)
            if definition_id:
                definition_id_fingerprint = hashlib.sha256(
                    definition_id.encode("utf-8")
                ).hexdigest()[:16]
        expected_version_value = payload.get("expected_version") if payload is not None else None
        expected_version = (
            expected_version_value
            if type(expected_version_value) is int and expected_version_value >= 0
            else None
        )
        etag_match = _WORKFLOW_DEFINITION_ETAG.fullmatch(if_match or "")
        if_match_version = None
        if etag_match is not None:
            if if_match is not None and if_match.startswith('"workflow-definition-v1-'):
                if_match_version = "v1"
            else:
                if_match_version = "v2"
        return _WorkflowRequestObservation(
            request_id=uuid4().hex,
            route_template=route_template,
            method=method,
            started_at=monotonic(),
            definition_id_fingerprint=definition_id_fingerprint,
            expected_version=expected_version,
            if_match_version=if_match_version,
        )

    def _log_workflow_request_started(
        self, observation: _WorkflowRequestObservation | None
    ) -> None:
        if observation is None or self._observer is None:
            return
        self._observer.workflow_ui_request(
            "client",
            request_id=observation.request_id,
            route_template=observation.route_template,
            method=observation.method,
            elapsed_ms=0,
            status=None,
            definition_id_fingerprint=observation.definition_id_fingerprint,
            expected_version=observation.expected_version,
            if_match_version=observation.if_match_version,
            started=True,
        )

    def _log_workflow_request(
        self,
        observation: _WorkflowRequestObservation | None,
        *,
        status: int | None,
        error_kind: str | None,
        response_payload: object | None = None,
    ) -> None:
        if observation is None or self._observer is None:
            return
        elapsed_ms = max(0.0, (monotonic() - observation.started_at) * 1000.0)
        response_fields: tuple[str, ...] | None = None
        response_revision: int | None = None
        response_metadata_version: int | None = None
        response_definition_matches: bool | None = None
        response_etag_version: str | None = None
        if isinstance(response_payload, Mapping):
            response_fields = tuple(
                sorted(
                    field
                    for field in response_payload
                    if isinstance(field, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", field)
                )[:16]
            )
            revision = response_payload.get("revision")
            if type(revision) is int and revision >= 0:
                response_revision = revision
            version = response_payload.get("version")
            if type(version) is int and version >= 0:
                response_metadata_version = version
            response_definition_id = response_payload.get("definition_id")
            if observation.definition_id_fingerprint is not None and isinstance(
                response_definition_id, str
            ):
                response_definition_matches = (
                    hashlib.sha256(response_definition_id.encode("utf-8")).hexdigest()[:16]
                    == observation.definition_id_fingerprint
                )
            if observation.route_template in {
                "/ui-api/control/workflow-definitions/{definition_id}",
                "/ui-api/control/workflow-definitions/{definition_id}/revisions/{revision}",
            }:
                response_etag = response_payload.get("etag")
                if isinstance(response_etag, str):
                    etag_match = _WORKFLOW_DEFINITION_ETAG.fullmatch(response_etag)
                    response_etag_version = (
                        "v1"
                        if etag_match is not None
                        and response_etag.startswith('"workflow-definition-v1-')
                        else "v2"
                        if etag_match is not None
                        else "invalid"
                    )
                else:
                    response_etag_version = "missing"
        self._observer.workflow_ui_request(
            "client",
            request_id=observation.request_id,
            route_template=observation.route_template,
            method=observation.method,
            elapsed_ms=elapsed_ms,
            status=status,
            error_kind=error_kind,
            definition_id_fingerprint=observation.definition_id_fingerprint,
            expected_version=observation.expected_version,
            if_match_version=observation.if_match_version,
            response_fields=response_fields,
            response_revision=response_revision,
            response_metadata_version=response_metadata_version,
            response_definition_matches=response_definition_matches,
            response_etag_version=response_etag_version,
        )

    def post_control_workflow(
        self,
        token: str,
        payload: Mapping[str, object],
        *,
        key: str,
    ) -> bool:
        if key in self._workflow_replies:
            return False
        if not isinstance(payload, Mapping):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        try:
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        except (UnicodeEncodeError, TypeError, ValueError):
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        if len(body) > _MAX_WORKFLOW_REQUEST_BYTES:
            self.workflow_failed.emit(key, 0, "request_too_large")
            return False
        request_url = self._url("/ui-api/control/workflows")
        observation = self._new_workflow_request_observation("POST", request_url)
        request = self._request(request_url)
        try:
            self._add_workflow_headers(
                request,
                token,
                json_body=True,
                request_id=None if observation is None else observation.request_id,
                transfer_timeout_ms=_WORKFLOW_POST_TRANSFER_TIMEOUT_MS,
            )
            reply = self._manager.post(request, body)
        except (UnicodeEncodeError, TypeError, ValueError):
            self._log_workflow_request(observation, status=0, error_kind="request_error")
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._track_workflow_reply(
            reply,
            key=key,
            response_limit=_MAX_WORKFLOW_DETAIL_RESPONSE_BYTES,
            success_statuses=frozenset({202}),
            observation=observation,
        )

    @staticmethod
    def _add_workflow_headers(
        request: QNetworkRequest,
        token: str,
        *,
        json_body: bool,
        request_id: str | None,
        transfer_timeout_ms: int,
    ) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("control token is unavailable")
        request.setRawHeader(b"Authorization", f"Bearer {token}".encode("ascii"))
        if request_id is not None:
            request.setRawHeader(b"X-CodexBridge-Request-ID", request_id.encode("ascii"))
        if json_body:
            request.setRawHeader(b"Content-Type", b"application/json")
        set_transfer_timeout = getattr(request, "setTransferTimeout", None)
        if callable(set_transfer_timeout):
            set_transfer_timeout(transfer_timeout_ms)

    def _start_workflow_request(
        self,
        method: str,
        url: QUrl,
        token: str,
        *,
        key: str,
        response_limit: int,
        success_statuses: frozenset[int],
        preserve_http_status: bool = False,
        body: bytes | None = None,
    ) -> bool:
        if key in self._workflow_replies:
            return False
        observation = self._new_workflow_request_observation(method, url)
        request = self._request(url)
        try:
            self._add_workflow_headers(
                request,
                token,
                json_body=body is not None,
                request_id=None if observation is None else observation.request_id,
                transfer_timeout_ms=(
                    _WORKFLOW_POST_TRANSFER_TIMEOUT_MS
                    if body is not None
                    else _WORKFLOW_GET_TRANSFER_TIMEOUT_MS
                ),
            )
            reply = (
                self._manager.get(request)
                if method == "GET"
                else self._manager.post(request, b"" if body is None else body)
            )
        except (UnicodeEncodeError, TypeError, ValueError):
            self._log_workflow_request(observation, status=0, error_kind="request_error")
            self.workflow_failed.emit(key, 0, "invalid_request")
            return False
        return self._track_workflow_reply(
            reply,
            key=key,
            response_limit=response_limit,
            success_statuses=success_statuses,
            preserve_http_status=preserve_http_status,
            observation=observation,
        )

    def _track_workflow_reply(
        self,
        reply: Any,
        *,
        key: str,
        response_limit: int,
        success_statuses: frozenset[int],
        preserve_http_status: bool = False,
        observation: _WorkflowRequestObservation | None = None,
    ) -> bool:
        if key in self._workflow_replies:
            reply.abort()
            reply.deleteLater()
            self._log_workflow_request(
                observation, status=self._status(reply), error_kind="cancelled"
            )
            return False
        self._workflow_replies[key] = reply
        self._workflow_response_sizes[key] = 0
        self._workflow_response_bodies[key] = bytearray()
        self._workflow_response_limits[key] = response_limit
        self._workflow_success_statuses[key] = success_statuses
        if observation is not None:
            self._workflow_request_observations[key] = observation
        if preserve_http_status:
            self._workflow_http_status_errors.add(key)
        reply.readyRead.connect(
            lambda key=key, reply=reply: self._consume_workflow_data(key, reply)
        )
        reply.finished.connect(lambda key=key, reply=reply: self._finish_workflow_json(key, reply))
        return True

    def _fail_workflow_reply(self, key: str, reply: Any, status: int, code: str) -> None:
        active_reply = self._workflow_replies.get(key)
        if active_reply is None or active_reply is not reply:
            return
        observation = self._workflow_request_observations.get(key)
        self._drop_workflow_reply(key)
        active_reply.abort()
        active_reply.deleteLater()
        self._log_workflow_request(
            observation,
            status=status,
            error_kind=(
                "response_too_large" if code == "response_too_large" else "invalid_response"
            ),
        )
        self.workflow_failed.emit(key, status, code)

    def _drop_workflow_reply(self, key: str) -> tuple[Any | None, bytes]:
        reply = self._workflow_replies.pop(key, None)
        self._workflow_response_sizes.pop(key, None)
        body = bytes(self._workflow_response_bodies.pop(key, bytearray()))
        self._workflow_response_limits.pop(key, None)
        self._workflow_success_statuses.pop(key, None)
        self._workflow_http_status_errors.discard(key)
        self._workflow_request_observations.pop(key, None)
        return reply, body

    def _consume_workflow_data(self, key: str, reply: Any) -> bool:
        active_reply = self._workflow_replies.get(key)
        if active_reply is None or active_reply is not reply:
            return False
        status = self._status(active_reply)
        limit = self._workflow_response_limits[key]
        remaining = max(1, limit - self._workflow_response_sizes[key] + 1)
        try:
            chunk = bytes(active_reply.read(remaining))
        except (AttributeError, TypeError, ValueError):
            self._fail_workflow_reply(key, active_reply, status, "invalid_response")
            return False
        size = self._workflow_response_sizes[key] + len(chunk)
        if size > limit:
            self._fail_workflow_reply(key, active_reply, status, "response_too_large")
            return False
        self._workflow_response_sizes[key] = size
        self._workflow_response_bodies[key].extend(chunk)
        return True

    @staticmethod
    def _workflow_error_code(body: bytes) -> str:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError):
            return "http_error"
        code = payload.get("error") if isinstance(payload, dict) else None
        return (
            code if isinstance(code, str) and _WORKFLOW_ERROR_CODE.fullmatch(code) else "http_error"
        )

    @staticmethod
    def _workflow_network_error(reply: Any) -> str | None:
        try:
            error = reply.error()
            error_value = getattr(error, "value", error)
            if error_value == QNetworkReply.NetworkError.NoError.value:
                return None
            if error_value == QNetworkReply.NetworkError.TimeoutError.value:
                return "timeout"
            return "network_error"
        except (AttributeError, TypeError):
            return None

    def _finish_workflow_json(self, key: str, reply: Any) -> None:
        active_reply = self._workflow_replies.get(key)
        if active_reply is None or active_reply is not reply:
            return
        if not self._consume_workflow_data(key, active_reply):
            return
        success_statuses = self._workflow_success_statuses.get(key, frozenset())
        preserve_http_status = key in self._workflow_http_status_errors
        observation = self._workflow_request_observations.get(key)
        _, body = self._drop_workflow_reply(key)
        status = self._status(active_reply)
        error_kind: str | None = None
        try:
            network_error = self._workflow_network_error(active_reply)
            status_error = status not in success_statuses and status != 0
            if status == 0:
                if error_kind is None:
                    error_kind = "timeout" if network_error == "timeout" else "network_error"
                raise ApiClientError(network_error or "network_error")
            if status_error:
                if network_error is not None and not preserve_http_status:
                    error_kind = "timeout" if network_error == "timeout" else "network_error"
                    raise ApiClientError(network_error)
                error_kind = "http_error"
                raise ApiClientError(self._workflow_error_code(body))
            # A complete, valid 2xx response confirms the operation even if Qt
            # also reports a transport error after receiving the response.
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                if network_error is not None:
                    error_kind = network_error
                    raise ApiClientError(network_error) from exc
                error_kind = "invalid_json"
                raise ApiClientError("invalid_json") from exc
            if not isinstance(payload, dict):
                if network_error is not None:
                    error_kind = network_error
                    raise ApiClientError(network_error)
                error_kind = "invalid_json"
                raise ApiClientError("invalid_json")
        except ApiClientError as exc:
            self._log_workflow_request(observation, status=status, error_kind=error_kind)
            self.workflow_failed.emit(key, status, str(exc))
        else:
            self._log_workflow_request(
                observation,
                status=status,
                error_kind=None,
                response_payload=payload,
            )
            self.workflow_succeeded.emit(key, status, payload)
        finally:
            active_reply.deleteLater()

    def abort_workflow_request(self, key: str) -> None:
        observation = self._workflow_request_observations.get(key)
        reply, _body = self._drop_workflow_reply(key)
        if reply is not None:
            self._log_workflow_request(
                observation, status=self._status(reply), error_kind="cancelled"
            )
            reply.abort()
            reply.deleteLater()

    def abort_workflow_requests(self) -> None:
        for key in tuple(self._workflow_replies):
            self.abort_workflow_request(key)

    def _finish_composer_json(self, key: str, reply: Any) -> None:
        if self._composer_replies.get(key) is not reply:
            return
        self._composer_replies.pop(key, None)
        private_response = key in self._private_control_replies
        self._private_control_replies.discard(key)
        network_reply = cast(QNetworkReply, reply)
        try:
            status = self._status(network_reply)
            if status and not 200 <= status <= 299:
                body = bytes(cast(Any, network_reply.readAll()))
                if len(body) <= _MAX_CONTROL_RESPONSE_BYTES:
                    try:
                        payload = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError, TypeError):
                        payload = None
                    validation_category = (
                        payload.get("category") if isinstance(payload, dict) else None
                    )
                    if (
                        isinstance(validation_category, str)
                        and validation_category in _COMPOSER_VALIDATION_CATEGORIES
                    ):
                        raise ApiClientError(validation_category)
                category = f"http_{status}" if status in {400, 403, 409, 502, 503} else "http_error"
                raise ApiClientError(category)
            if self._has_network_error(network_reply) or status == 0:
                raise ApiClientError("network_error")
            try:
                body = bytes(cast(Any, network_reply.readAll()))
                if private_response and len(body) > _MAX_CONTROL_RESPONSE_BYTES:
                    raise ApiClientError("invalid_response")
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                raise ApiClientError("invalid_response") from exc
        except ApiClientError as exc:
            self.composer_json_failed.emit(key, str(exc))
        else:
            self.composer_json_succeeded.emit(key, payload)
        finally:
            network_reply.deleteLater()

    def post_control_shutdown(self, token: str, *, key: str) -> bool:
        if key in self._control_replies:
            return False
        try:
            request = self._request(self._url("/ui-api/control/shutdown"))
            request.setRawHeader(b"Authorization", f"Bearer {token}".encode("ascii"))
            reply = self._manager.post(request, b"")
        except (UnicodeEncodeError, TypeError, ValueError):
            self.control_failed.emit(key, "Bridge control request failed")
            return False
        self._control_replies[key] = reply
        self._control_response_sizes[key] = 0
        self._control_response_bodies[key] = bytearray()
        self._control_kinds[key] = "shutdown"
        reply.readyRead.connect(lambda key=key, reply=reply: self._consume_control_data(key, reply))
        reply.finished.connect(lambda key=key, reply=reply: self._finish_control(key, reply))
        return True

    def post_control_approval(
        self,
        token: str,
        *,
        request_id: RequestId,
        decision: ApprovalDecision,
        key: str,
    ) -> bool:
        if key in self._control_replies:
            return False
        if (
            isinstance(request_id, bool)
            or not isinstance(request_id, (int, str))
            or not isinstance(decision, str)
            or decision not in _APPROVAL_DECISIONS
        ):
            self.control_failed.emit(key, "Bridge control request failed")
            return False
        try:
            request = self._request(self._url("/ui-api/control/approval"))
            request.setRawHeader(b"Authorization", f"Bearer {token}".encode("ascii"))
            request.setRawHeader(b"Content-Type", b"application/json")
            body = json.dumps(
                {"request_id": request_id, "decision": decision}, separators=(",", ":")
            ).encode("utf-8")
            reply = self._manager.post(request, body)
        except (UnicodeEncodeError, TypeError, ValueError):
            self.control_failed.emit(key, "Bridge control request failed")
            return False
        self._control_replies[key] = reply
        self._control_response_sizes[key] = 0
        self._control_response_bodies[key] = bytearray()
        self._control_kinds[key] = "approval"
        reply.readyRead.connect(lambda key=key, reply=reply: self._consume_control_data(key, reply))
        reply.finished.connect(lambda key=key, reply=reply: self._finish_control(key, reply))
        return True

    def _fail_control_reply(self, key: str, reply: Any) -> None:
        active_reply = self._control_replies.get(key)
        if active_reply is not reply:
            return
        self._control_replies.pop(key, None)
        self._control_response_sizes.pop(key, None)
        self._control_response_bodies.pop(key, None)
        self._control_kinds.pop(key, None)
        active_reply.abort()
        active_reply.deleteLater()
        self.control_failed.emit(key, "Bridge control request failed")

    def _consume_control_data(self, key: str, reply: Any) -> bool:
        active_reply = self._control_replies.get(key)
        if active_reply is None or active_reply is not reply:
            return False
        try:
            chunk = bytes(active_reply.read(_MAX_CONTROL_RESPONSE_BYTES + 1))
        except (AttributeError, TypeError, ValueError):
            self._fail_control_reply(key, reply)
            return False
        size = self._control_response_sizes.get(key, 0) + len(chunk)
        self._control_response_sizes[key] = size
        if size > _MAX_CONTROL_RESPONSE_BYTES:
            self._fail_control_reply(key, reply)
            return False
        self._control_response_bodies.setdefault(key, bytearray()).extend(chunk)
        return True

    def _finish_control(self, key: str, reply: Any) -> None:
        active_reply = self._control_replies.get(key)
        if active_reply is None or active_reply is not reply:
            return
        if not self._consume_control_data(key, reply):
            return
        self._control_replies.pop(key, None)
        self._control_response_sizes.pop(key, None)
        body = bytes(self._control_response_bodies.pop(key, bytearray()))
        kind = self._control_kinds.pop(key, "shutdown")
        try:
            status = self._status(reply)
            if self._has_network_error(reply):
                raise ApiClientError("Bridge control request failed")
            if kind == "approval":
                if status == 409:
                    raise ApiClientError("Approval already resolved")
                if status != 200:
                    raise ApiClientError("Bridge control request failed")
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, TypeError) as exc:
                    raise ApiClientError("Invalid approval response") from exc
                if not isinstance(payload, dict) or payload.get("status") != "approval_resolved":
                    raise ApiClientError("Invalid approval response")
            elif status != 202:
                raise ApiClientError("Bridge control request failed")
            self.control_succeeded.emit(key)
        except ApiClientError as exc:
            self.control_failed.emit(key, str(exc))
        finally:
            reply.deleteLater()

    def start_stream(self, thread_id: str, generation: int) -> None:
        self.stop_stream()
        self._stream_generation = generation
        self._stream_parser = SseParser()
        self._stream_connected = False
        reply = self._manager.get(
            self._request(self._url("/ui-api/events", {"thread_id": thread_id}))
        )
        self._stream_reply = reply
        meta_data_changed = getattr(reply, "metaDataChanged", None)
        if meta_data_changed is not None:
            meta_data_changed.connect(
                lambda generation=generation, reply=reply: self._mark_stream_connected(
                    generation, reply
                )
            )
        reply.readyRead.connect(
            lambda generation=generation, reply=reply: self._consume_stream(generation, reply)
        )
        reply.finished.connect(
            lambda generation=generation, reply=reply: self._finish_stream(generation, reply)
        )
        self.stream_state_changed.emit(generation, "reconnecting")

    def start_global_stream(self, generation: int) -> None:
        """Subscribe to live activity for all threads without requesting history replay."""
        self.stop_global_stream()
        self._global_stream_generation = generation
        self._global_stream_parser = SseParser()
        self._global_stream_connected = False
        reply = self._manager.get(self._request(self._url("/ui-api/events")))
        self._global_stream_reply = reply
        meta_data_changed = getattr(reply, "metaDataChanged", None)
        if meta_data_changed is not None:
            meta_data_changed.connect(
                lambda generation=generation, reply=reply: self._mark_global_stream_connected(
                    generation, reply
                )
            )
        reply.readyRead.connect(
            lambda generation=generation, reply=reply: self._consume_global_stream(
                generation, reply
            )
        )
        reply.finished.connect(
            lambda generation=generation, reply=reply: self._finish_global_stream(generation, reply)
        )
        self.global_stream_state_changed.emit(generation, "reconnecting")

    def _mark_global_stream_connected(self, generation: int, reply: Any) -> None:
        if self._active_global_stream(generation, reply) and not self._global_stream_connected:
            self._global_stream_connected = True
            self.global_stream_state_changed.emit(generation, "connected")

    def _active_global_stream(self, generation: int, reply: Any) -> bool:
        return self._global_stream_generation == generation and self._global_stream_reply is reply

    def _consume_global_stream(self, generation: int, reply: Any) -> None:
        if not self._active_global_stream(generation, reply) or self._global_stream_parser is None:
            return
        try:
            events = self._global_stream_parser.feed(bytes(reply.readAll()))
        except SseProtocolError:
            self._close_global_stream(generation, reply)
            return
        self._mark_global_stream_connected(generation, reply)
        for event in events:
            activity = parse_activity_event(event)
            if activity is not None and self._active_global_stream(generation, reply):
                self.global_activity_received.emit(generation, activity)

    def _finish_global_stream(self, generation: int, reply: Any) -> None:
        if not self._active_global_stream(generation, reply):
            return
        parser = self._global_stream_parser
        if not self._has_network_error(reply) and self._status(reply) in range(200, 300):
            try:
                events = parser.finish() if parser is not None else ()
            except SseProtocolError:
                events = ()
            for event in events:
                activity = parse_activity_event(event)
                if activity is not None:
                    self.global_activity_received.emit(generation, activity)
        self._global_stream_reply = None
        self._global_stream_generation = None
        self._global_stream_parser = None
        self._global_stream_connected = False
        reply.deleteLater()
        self.global_stream_state_changed.emit(generation, "disconnected")

    def _close_global_stream(self, generation: int, reply: Any) -> None:
        if not self._active_global_stream(generation, reply):
            return
        self._global_stream_reply = None
        self._global_stream_generation = None
        self._global_stream_parser = None
        self._global_stream_connected = False
        reply.abort()
        reply.deleteLater()
        self.global_stream_state_changed.emit(generation, "disconnected")

    def _mark_stream_connected(self, generation: int, reply: Any) -> None:
        if self._active_stream(generation, reply) and not self._stream_connected:
            self._stream_connected = True
            self.stream_state_changed.emit(generation, "connected")

    def _active_stream(self, generation: int, reply: Any) -> bool:
        return self._stream_generation == generation and self._stream_reply is reply

    def _consume_stream(self, generation: int, reply: Any) -> None:
        if not self._active_stream(generation, reply) or self._stream_parser is None:
            return
        try:
            events = self._stream_parser.feed(bytes(reply.readAll()))
        except SseProtocolError:
            self._close_stream(generation, reply)
            return
        self._mark_stream_connected(generation, reply)
        for event in events:
            activity = parse_activity_event(event)
            if activity is not None and self._active_stream(generation, reply):
                self.activity_received.emit(generation, activity)

    def _finish_stream(self, generation: int, reply: Any) -> None:
        if not self._active_stream(generation, reply):
            return
        parser = self._stream_parser
        if not self._has_network_error(reply) and self._status(reply) in range(200, 300):
            try:
                events = parser.finish() if parser is not None else ()
            except SseProtocolError:
                events = ()
            for event in events:
                activity = parse_activity_event(event)
                if activity is not None:
                    self.activity_received.emit(generation, activity)
        self._stream_reply = None
        self._stream_generation = None
        self._stream_parser = None
        self._stream_connected = False
        reply.deleteLater()
        self.stream_state_changed.emit(generation, "disconnected")

    def _close_stream(self, generation: int, reply: Any) -> None:
        if not self._active_stream(generation, reply):
            return
        self._stream_reply = None
        self._stream_generation = None
        self._stream_parser = None
        self._stream_connected = False
        reply.abort()
        reply.deleteLater()
        self.stream_state_changed.emit(generation, "disconnected")

    def abort_json_group(self, prefix: str) -> None:
        for key, reply in tuple(self._json_replies.items()):
            if key.startswith(prefix):
                self._json_replies.pop(key, None)
                reply.abort()
                reply.deleteLater()

    def stop_stream(self) -> None:
        if self._stream_reply is None:
            return
        reply, generation = self._stream_reply, self._stream_generation
        self._stream_reply = None
        self._stream_generation = None
        self._stream_parser = None
        self._stream_connected = False
        reply.abort()
        reply.deleteLater()
        if generation is not None:
            self.stream_state_changed.emit(generation, "idle")

    def stop_global_stream(self) -> None:
        if self._global_stream_reply is None:
            return
        reply, generation = self._global_stream_reply, self._global_stream_generation
        self._global_stream_reply = None
        self._global_stream_generation = None
        self._global_stream_parser = None
        self._global_stream_connected = False
        reply.abort()
        reply.deleteLater()
        if generation is not None:
            self.global_stream_state_changed.emit(generation, "idle")

    def abort_all(self) -> None:
        for reply in tuple(self._json_replies.values()):
            reply.abort()
            reply.deleteLater()
        self._json_replies.clear()
        for reply in tuple(self._control_replies.values()):
            reply.abort()
            reply.deleteLater()
        self._control_replies.clear()
        self._control_response_sizes.clear()
        self._control_response_bodies.clear()
        self._control_kinds.clear()
        self.abort_workflow_requests()
        composer_replies = tuple(self._composer_replies.values())
        self._composer_replies.clear()
        self._private_control_replies.clear()
        for reply in composer_replies:
            reply.abort()
            reply.deleteLater()
        self.stop_stream()
        self.stop_global_stream()
