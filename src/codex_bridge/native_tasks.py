from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

NATIVE_TASK_THREAD_PREFIX = "codexbridge-native-task:v1:"
NATIVE_TASK_TURN_PREFIX = "codexbridge-native-task-turn:v1:"
_MAX_RESULT_BYTES = 16 * 1024
_MAX_WAIT_SECONDS = 300.0
_TERMINAL_STATES = frozenset({"completed", "failed", "interrupted", "unknown"})
_SAFE_CODES = frozenset(
    {
        "workflow_definition_invalid",
        "workflow_contract_required",
        "workflow_contract_invalid",
        "workflow_contract_unavailable",
        "workflow_definition_service_unavailable",
        "workflow_permission_denied",
        "internal_error",
    }
)
_TASK_KINDS = frozenset({"workflow_definition_validation"})


@dataclass(frozen=True, slots=True)
class NativeTaskStart:
    task_id: str
    thread_id: str
    turn_id: str
    task_kind: str
    status: str

    def to_dict(self) -> dict[str, str]:
        return {
            "task_id": self.task_id,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "task_kind": self.task_kind,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class _TaskRow:
    task_id: str
    task_kind: str
    state: str
    created_at: str
    started_at: str | None
    finished_at: str | None
    result_json: str | None
    error_code: str | None


TerminalPublisher = Callable[[str, str, str], None]
TaskOperation = Callable[[], Awaitable[Mapping[str, Any]]]


class NativeTaskError(RuntimeError):
    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code if error_code in _SAFE_CODES else "internal_error"


class NativeTaskRegistry:
    """Persist bounded metadata for asynchronous Bridge-owned machine tasks."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._conditions: dict[str, asyncio.Condition] = {}
        self._condition_waiters: dict[str, int] = {}
        self._terminal_publisher: TerminalPublisher | None = None
        self._initialized = False
        self._closing = False

    def initialize(self) -> None:
        if self._initialized:
            return
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        now = _utc_now()
        with self._connect() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version not in {0, 1}:
                raise RuntimeError("native task store version is unsupported")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS native_tasks ("
                "task_id TEXT PRIMARY KEY, task_kind TEXT NOT NULL, state TEXT NOT NULL, "
                "created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, "
                "result_json TEXT, error_code TEXT)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS native_tasks_state_idx "
                "ON native_tasks(state, created_at)"
            )
            connection.execute("PRAGMA user_version = 1")
            connection.execute(
                "UPDATE native_tasks SET state='unknown', "
                "error_code='bridge_restarted_before_start', "
                "finished_at=COALESCE(finished_at, ?) WHERE state='queued'",
                (now,),
            )
            connection.execute(
                "UPDATE native_tasks SET state='interrupted', error_code='bridge_restarted', "
                "finished_at=COALESCE(finished_at, ?) WHERE state='in_progress'",
                (now,),
            )
        self._initialized = True

    def set_terminal_publisher(self, publisher: TerminalPublisher | None) -> None:
        self._terminal_publisher = publisher

    async def submit(self, task_kind: str, operation: TaskOperation) -> dict[str, str]:
        self._require_initialized()
        if task_kind not in _TASK_KINDS:
            raise ValueError("unsupported native task kind")
        if self._closing:
            raise RuntimeError("native task registry is closing")
        task_id = uuid.uuid4().hex
        created_at = _utc_now()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO native_tasks(task_id, task_kind, state, created_at) "
                "VALUES (?, ?, 'queued', ?)",
                (task_id, task_kind, created_at),
            )
        task = asyncio.create_task(self._run(task_id, operation))
        self._tasks[task_id] = task

        def remove_finished_task(completed: asyncio.Task[None]) -> None:
            self._remove_task(task_id, completed)

        task.add_done_callback(remove_finished_task)
        return NativeTaskStart(
            task_id=task_id,
            thread_id=self.thread_id(task_id),
            turn_id=self.turn_id(task_id),
            task_kind=task_kind,
            status="queued",
        ).to_dict()

    async def status(self, thread_id: str, turn_id: str | None = None) -> dict[str, Any]:
        self._require_initialized()
        task_id = self.task_id_from_thread(thread_id)
        if task_id is None:
            raise ValueError("native task thread id is invalid")
        row = self._get(task_id)
        if row is None:
            raise ValueError("native task was not found")
        expected_turn = self.turn_id(task_id)
        if turn_id is not None and turn_id != expected_turn:
            raise ValueError("native task turn id does not match")
        return self._status_json(row, expected_turn)

    async def wait(
        self,
        thread_id: str,
        turn_id: str,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        self._require_initialized()
        if timeout_seconds is not None and (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds < 0
        ):
            raise ValueError("timeout_seconds must not be negative")
        timeout = (
            _MAX_WAIT_SECONDS
            if timeout_seconds is None
            else min(float(timeout_seconds), _MAX_WAIT_SECONDS)
        )
        task_id = self.task_id_from_thread(thread_id)
        if task_id is None:
            raise ValueError("native task thread id is invalid")
        expected_turn = self.turn_id(task_id)
        if turn_id != expected_turn:
            raise ValueError("native task turn id does not match")
        initial = self._get(task_id)
        if initial is None:
            raise ValueError("native task was not found")
        if initial.state in _TERMINAL_STATES or timeout == 0:
            return self._status_json(initial, expected_turn)
        deadline = asyncio.get_running_loop().time() + timeout
        condition = self._condition(task_id)
        try:
            while True:
                row = self._get(task_id)
                if row is None:
                    raise ValueError("native task was not found")
                result = self._status_json(row, expected_turn)
                if row.state in _TERMINAL_STATES:
                    return result
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return result
                try:
                    async with condition:
                        row = self._get(task_id)
                        if row is None:
                            raise ValueError("native task was not found")
                        if row.state in _TERMINAL_STATES:
                            return self._status_json(row, expected_turn)
                        await asyncio.wait_for(condition.wait(), timeout=remaining)
                except TimeoutError:
                    row = self._get(task_id)
                    if row is None:
                        raise ValueError("native task was not found") from None
                    return self._status_json(row, expected_turn)
        finally:
            self._release_condition(task_id, condition)

    async def list_running(self, *, limit: int = 100) -> list[dict[str, Any]]:
        self._require_initialized()
        if type(limit) is not int or not 1 <= limit <= 101:
            raise ValueError("native task limit must be between 1 and 101")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT task_id, task_kind, state, created_at, started_at, finished_at, "
                "result_json, error_code FROM native_tasks "
                "WHERE state IN ('queued', 'in_progress') "
                "ORDER BY created_at DESC, task_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._thread_json(_task_row(row)) for row in rows]

    async def close(self) -> None:
        if not self._initialized or self._closing:
            return
        self._closing = True
        tasks = tuple(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        now = _utc_now()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT task_id, task_kind, state, created_at, started_at, finished_at, "
                "result_json, error_code FROM native_tasks WHERE state IN ('queued','in_progress')"
            ).fetchall()
            connection.execute(
                "UPDATE native_tasks SET state='interrupted', error_code='bridge_shutdown', "
                "finished_at=COALESCE(finished_at, ?) WHERE state IN ('queued','in_progress')",
                (now,),
            )
        for value in rows:
            row = _task_row(value)
            if row.state in {"queued", "in_progress"}:
                self._publish_terminal(row.task_id, "interrupted")
            await self._notify(row.task_id)
        self._closing = False

    async def validate_event_target(self, thread_id: str, turn_id: str | None) -> bool:
        try:
            await self.status(thread_id, turn_id)
        except (RuntimeError, ValueError, sqlite3.Error):
            return False
        return True

    @staticmethod
    def thread_id(task_id: str) -> str:
        return NATIVE_TASK_THREAD_PREFIX + task_id

    @staticmethod
    def turn_id(task_id: str) -> str:
        return NATIVE_TASK_TURN_PREFIX + task_id

    @staticmethod
    def task_id_from_thread(thread_id: str) -> str | None:
        if not thread_id.startswith(NATIVE_TASK_THREAD_PREFIX):
            return None
        task_id = thread_id[len(NATIVE_TASK_THREAD_PREFIX) :]
        return task_id if re.fullmatch(r"[0-9a-f]{32}", task_id) else None

    def _condition(self, task_id: str) -> asyncio.Condition:
        condition = self._conditions.get(task_id)
        if condition is None:
            condition = asyncio.Condition()
            self._conditions[task_id] = condition
            self._condition_waiters[task_id] = 0
        self._condition_waiters[task_id] += 1
        return condition

    def _release_condition(self, task_id: str, condition: asyncio.Condition) -> None:
        waiters = self._condition_waiters.get(task_id, 0) - 1
        if waiters <= 0:
            self._condition_waiters.pop(task_id, None)
            if self._conditions.get(task_id) is condition:
                self._conditions.pop(task_id, None)
            return
        self._condition_waiters[task_id] = waiters

    def _remove_task(self, task_id: str, _completed: asyncio.Task[None]) -> None:
        self._tasks.pop(task_id, None)

    async def _run(self, task_id: str, operation: TaskOperation) -> None:
        now = _utc_now()
        with self._connect() as connection:
            changed = connection.execute(
                "UPDATE native_tasks SET state='in_progress', started_at=? "
                "WHERE task_id=? AND state='queued'",
                (now, task_id),
            ).rowcount
        await self._notify(task_id)
        if not changed:
            return
        try:
            result = await operation()
            self._finish(task_id, "completed", _safe_result(result), None)
        except asyncio.CancelledError:
            self._finish(task_id, "interrupted", None, "bridge_shutdown")
            raise
        except NativeTaskError as error:
            self._finish(task_id, "failed", None, error.error_code)
        except Exception:
            self._finish(task_id, "failed", None, "internal_error")
        finally:
            row = self._get(task_id)
            if row is not None and row.state in _TERMINAL_STATES:
                event_status = _event_status(row)
                if event_status is not None:
                    self._publish_terminal(task_id, event_status)
            await self._notify(task_id)

    def _finish(
        self,
        task_id: str,
        state: str,
        result: dict[str, Any] | None,
        error_code: str | None,
    ) -> None:
        result_json = (
            None
            if result is None
            else json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        )
        if result_json is not None and len(result_json.encode("utf-8")) > _MAX_RESULT_BYTES:
            state, result_json, error_code = "failed", None, "response_too_large"
        with self._connect() as connection:
            connection.execute(
                "UPDATE native_tasks SET state=?, finished_at=?, result_json=?, error_code=? "
                "WHERE task_id=? AND state='in_progress'",
                (state, _utc_now(), result_json, error_code, task_id),
            )

    def _get(self, task_id: str) -> _TaskRow | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT task_id, task_kind, state, created_at, started_at, finished_at, "
                "result_json, error_code FROM native_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
        return None if row is None else _task_row(row)

    async def _notify(self, task_id: str) -> None:
        condition = self._conditions.get(task_id)
        if condition is None:
            return
        async with condition:
            condition.notify_all()

    def _publish_terminal(self, task_id: str, status: str) -> None:
        publisher = self._terminal_publisher
        if publisher is not None:
            try:
                publisher(self.thread_id(task_id), self.turn_id(task_id), status)
            except Exception:
                return

    @staticmethod
    def _status_json(row: _TaskRow, turn_id: str) -> dict[str, Any]:
        state = _codex_state(row.state)
        observed_at = row.finished_at or _utc_now()
        live = row.state in {"queued", "in_progress"}
        native_task: dict[str, Any] = {
            "task_id": row.task_id,
            "task_kind": row.task_kind,
            "status": row.state,
            "result": _decode_result(row.result_json),
            "created_at": row.created_at,
            "started_at": row.started_at,
            "completed_at": row.finished_at,
            "elapsed_ms": _elapsed_ms(row.created_at, row.finished_at or observed_at),
            "error_code": row.error_code,
        }
        needs_attention = row.state in {"failed", "interrupted", "unknown"} or (
            row.state == "completed"
            and isinstance(native_task["result"], Mapping)
            and native_task["result"].get("valid") is False
        )
        reason = row.error_code
        if row.state == "completed" and needs_attention:
            reason = "validation_invalid"
        return {
            "thread_id": NativeTaskRegistry.thread_id(row.task_id),
            "turn_id": turn_id,
            "thread_metadata": {
                "model_provider": None,
                "model": None,
                "reasoning_effort": None,
                "cli_version": None,
                "sandbox_mode": None,
                "approval_policy": None,
                "approvals_reviewer": None,
            },
            "state": state,
            "latest_agent_message": "",
            "current_diff": "",
            "pending_request": None,
            "error": None if row.error_code is None else {"code": row.error_code},
            "current_execution": {
                "thread_id": NativeTaskRegistry.thread_id(row.task_id),
                "turn_id": turn_id,
                "status": row.state,
                "state": state,
                "evidence": "live" if live else "persisted",
                "observed_at": observed_at,
                "needs_attention": needs_attention,
                "task_kind": row.task_kind,
            },
            "last_turn": {
                "turn_id": turn_id,
                "status": state,
                "observed_at": observed_at,
                "reason": reason,
                "category": "native_task",
                "evidence": "live" if live else "persisted",
                "needs_attention": needs_attention,
            },
            "latest_activity": None,
            "recent_activities": [],
            "native_task": native_task,
        }

    @classmethod
    def _thread_json(cls, row: _TaskRow) -> dict[str, Any]:
        status = cls._status_json(row, cls.turn_id(row.task_id))
        return {
            "id": status["thread_id"],
            "name": "Workflow definition validation",
            "createdAt": row.created_at,
            "updatedAt": row.finished_at or row.started_at or row.created_at,
            "state": status["state"],
            "current_execution": status["current_execution"],
            "last_turn": status["last_turn"],
            "needs_attention": status["last_turn"]["needs_attention"],
            "task_kind": row.task_kind,
        }

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        return connection

    def _require_initialized(self) -> None:
        if not self._initialized:
            raise RuntimeError("native task registry is not initialized")


def is_native_task_thread_id(thread_id: str) -> bool:
    return thread_id.startswith(NATIVE_TASK_THREAD_PREFIX)


def _task_row(row: sqlite3.Row) -> _TaskRow:
    return _TaskRow(
        task_id=str(row["task_id"]),
        task_kind=str(row["task_kind"]),
        state=str(row["state"]),
        created_at=str(row["created_at"]),
        started_at=None if row["started_at"] is None else str(row["started_at"]),
        finished_at=None if row["finished_at"] is None else str(row["finished_at"]),
        result_json=None if row["result_json"] is None else str(row["result_json"]),
        error_code=None if row["error_code"] is None else str(row["error_code"]),
    )


def _safe_result(result: Mapping[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    valid = result.get("valid")
    if type(valid) is bool:
        safe["valid"] = valid
    for key in ("source_sha256", "canonical_sha256", "contract_sha256"):
        value = result.get(key)
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
            safe[key] = value
    max_jobs = result.get("max_live_codex_jobs")
    if type(max_jobs) is int and max_jobs in {1, 2, 3}:
        safe["max_live_codex_jobs"] = max_jobs
    contract_version = result.get("contract_version")
    if type(contract_version) is int and 1 <= contract_version <= 1000:
        safe["contract_version"] = contract_version
    for key in ("validation_error", "error_code"):
        value = result.get(key)
        if isinstance(value, str) and value in _SAFE_CODES:
            safe[key] = value
    return safe


def _decode_result(value: str | None) -> dict[str, Any] | None:
    if value is None:
        return None
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _codex_state(state: str) -> str:
    return "in_progress" if state in {"queued", "in_progress"} else state


def _event_status(row: _TaskRow) -> str | None:
    if row.state == "completed":
        return "completed"
    if row.state in {"failed", "interrupted"}:
        return "interrupted" if row.state == "interrupted" else "failed"
    return None


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _elapsed_ms(started_at: str, finished_at: str | None) -> int | None:
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = (
            datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
            if finished_at
            else datetime.now(UTC)
        )
    except ValueError:
        return None
    return max(0, int((end - start).total_seconds() * 1000))
