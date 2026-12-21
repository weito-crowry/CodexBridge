from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from codex_bridge.bridge import Bridge
from codex_bridge.final_answers import (
    MAX_FINAL_ANSWER_UTF16_CODE_UNITS,
    MAX_IDENTIFIER_UTF16_CODE_UNITS,
    FinalAnswerStore,
    default_final_answer_database_path,
)
from codex_bridge.paths import AllowedPathPolicy
from codex_bridge.state import StateStore
from tests.bridge_test_fakes import FakeAppServer

THREAD_ID = "thread-final-1"
TURN_ID = "turn-final-1"
FINAL_TEXT = "Confirmed final answer with citation metadata preserved."


def _bridge(tmp_path: Path, database_path: Path | None = None) -> tuple[Bridge, FinalAnswerStore]:
    store = FinalAnswerStore(database_path or tmp_path / "final-answers.sqlite3")
    bridge = Bridge(
        FakeAppServer(),
        StateStore(),
        AllowedPathPolicy((str(tmp_path),)),
        final_answer_store=store,
    )
    return bridge, store


def _item(
    bridge: Bridge,
    *,
    thread_id: str = THREAD_ID,
    turn_id: str = TURN_ID,
    item_id: str = "item-final-1",
    phase: str = "final_answer",
    text: object = FINAL_TEXT,
) -> None:
    bridge.handle_notification(
        {
            "method": "item/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": {
                    "id": item_id,
                    "type": "agentMessage",
                    "phase": phase,
                    "text": text,
                },
            },
        }
    )


def _terminal(
    bridge: Bridge,
    status: str = "completed",
    *,
    thread_id: str = THREAD_ID,
    turn_id: str = TURN_ID,
    event_turn_id: str | None = None,
) -> None:
    bridge.handle_notification(
        {
            "method": "turn/completed",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id if event_turn_id is None else event_turn_id,
                "turn": {"id": turn_id, "status": status},
            },
        }
    )


def _text_digest(result: dict[str, object]) -> str:
    text = result.get("text")
    if not isinstance(text, str):
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _create_v1_database(
    database_path: Path,
    *,
    items: list[tuple[str, str, float]],
    issue: str | None = None,
) -> None:
    with sqlite3.connect(database_path) as connection:
        connection.executescript(
            """
            CREATE TABLE final_items (
                thread_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                answer_text TEXT NOT NULL,
                answer_sha256 TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (thread_id, turn_id, item_id)
            );
            CREATE TABLE terminal_evidence (
                thread_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (thread_id, turn_id)
            );
            CREATE TABLE issues (
                thread_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (thread_id, turn_id, reason)
            );
            PRAGMA user_version=1;
            """
        )
        for item_id, text, updated_at in items:
            connection.execute(
                """
                INSERT INTO final_items (
                    thread_id, turn_id, item_id, answer_text, answer_sha256, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    THREAD_ID,
                    TURN_ID,
                    item_id,
                    text,
                    hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    updated_at,
                ),
            )
        connection.execute(
            """
            INSERT INTO terminal_evidence (thread_id, turn_id, status, updated_at)
            VALUES (?, ?, 'completed', 100.0)
            """,
            (THREAD_ID, TURN_ID),
        )
        if issue is not None:
            connection.execute(
                """
                INSERT INTO issues (thread_id, turn_id, reason, updated_at)
                VALUES (?, ?, ?, 100.0)
                """,
                (THREAD_ID, TURN_ID, issue),
            )


def test_v1_single_candidate_remains_read_only_and_migrates_on_write(tmp_path: Path) -> None:
    database_path = tmp_path / "v1-single.sqlite3"
    _create_v1_database(database_path, items=[("item-legacy", FINAL_TEXT, 10.0)])
    store = FinalAnswerStore(database_path, clock=lambda: 100.0)

    before_migration = store.read(THREAD_ID, TURN_ID)
    with sqlite3.connect(database_path) as connection:
        version_after_read = connection.execute("PRAGMA user_version").fetchone()[0]

    store.record_terminal(THREAD_ID, TURN_ID, "completed")
    after_migration = store.read(THREAD_ID, TURN_ID)
    with sqlite3.connect(database_path) as connection:
        version_after_write = connection.execute("PRAGMA user_version").fetchone()[0]
        received_orders = connection.execute(
            "SELECT received_order FROM final_items WHERE thread_id=? AND turn_id=?",
            (THREAD_ID, TURN_ID),
        ).fetchall()

    assert before_migration["status"] == "retrieved"
    assert before_migration["item_id"] == "item-legacy"
    assert version_after_read == 1
    assert after_migration["status"] == "retrieved"
    assert after_migration["item_id"] == "item-legacy"
    assert version_after_write == 2
    assert received_orders == [(1,)]


def test_v1_multiple_candidates_and_legacy_issue_remain_retrievable(tmp_path: Path) -> None:
    database_path = tmp_path / "v1-multiple.sqlite3"
    _create_v1_database(
        database_path,
        items=[
            ("item-legacy-1", "First legacy answer.", 90.0),
            ("item-legacy-2", "Second legacy answer.", 10.0),
        ],
        issue="multiple_final_answers",
    )
    store = FinalAnswerStore(database_path, clock=lambda: 100.0)

    before_migration = store.read(THREAD_ID, TURN_ID)
    store.record_terminal(THREAD_ID, TURN_ID, "completed")
    after_migration = store.read(THREAD_ID, TURN_ID)
    with sqlite3.connect(database_path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        rows = connection.execute(
            "SELECT item_id, received_order FROM final_items "
            "WHERE thread_id=? AND turn_id=? ORDER BY received_order",
            (THREAD_ID, TURN_ID),
        ).fetchall()
        issue_count = connection.execute(
            "SELECT COUNT(*) FROM issues WHERE thread_id=? AND turn_id=? "
            "AND reason='multiple_final_answers'",
            (THREAD_ID, TURN_ID),
        ).fetchone()[0]

    assert before_migration["status"] == "retrieved"
    assert before_migration["item_id"] == "item-legacy-2"
    assert after_migration["status"] == "retrieved"
    assert after_migration["item_id"] == "item-legacy-2"
    assert _text_digest(after_migration) == hashlib.sha256(b"Second legacy answer.").hexdigest()
    assert version == 2
    assert rows == [("item-legacy-1", 1), ("item-legacy-2", 2)]
    assert issue_count == 1

    store.record_final_answer(THREAD_ID, TURN_ID, "item-legacy-3", "Third legacy answer.")
    after_third_item = store.read(THREAD_ID, TURN_ID)

    assert after_third_item["status"] == "retrieved"
    assert after_third_item["item_id"] == "item-legacy-3"
    assert _text_digest(after_third_item) == hashlib.sha256(b"Third legacy answer.").hexdigest()


def test_final_answer_is_pending_until_completed_terminal_is_persisted(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge)
    pending = bridge.final_answer(THREAD_ID, TURN_ID)

    assert pending["status"] == "pending"
    assert pending["reason"] == "turn_terminal_not_observed"
    assert "text" not in pending

    _terminal(bridge)
    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert result["thread_id"] == THREAD_ID
    assert result["turn_id"] == TURN_ID
    assert result["source"] == "app_server.item/completed.agentMessage.phase=final_answer"
    assert _text_digest(result) == hashlib.sha256(FINAL_TEXT.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("phase", ["commentary", "analysis", "unknown", None])
def test_non_final_agent_messages_do_not_become_confirmed_answers(
    tmp_path: Path, phase: str | None
) -> None:
    bridge, _store = _bridge(tmp_path)

    if phase is None:
        _item(bridge, phase="")
    else:
        _item(bridge, phase=phase)
    bridge.handle_notification(
        {
            "method": "item/agentMessage/delta",
            "params": {"threadId": THREAD_ID, "turnId": TURN_ID, "delta": FINAL_TEXT},
        }
    )
    bridge.handle_notification(
        {
            "method": "item/completed",
            "params": {
                "threadId": THREAD_ID,
                "turnId": TURN_ID,
                "item": {"id": "reasoning-1", "type": "reasoning", "text": FINAL_TEXT},
            },
        }
    )
    _terminal(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "unavailable"
    assert result["reason"] == "no_confirmed_final_answer"
    assert "text" not in result
    snapshot = bridge._state.snapshot_if_known(THREAD_ID, TURN_ID)
    assert snapshot is not None
    latest_message = snapshot["latest_agent_message"]
    assert (
        hashlib.sha256(latest_message.encode("utf-8")).hexdigest()
        == hashlib.sha256((FINAL_TEXT + FINAL_TEXT).encode("utf-8")).hexdigest()
    )


def test_duplicate_same_item_and_content_is_idempotent(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge)
    _item(bridge)
    _terminal(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert _text_digest(result) == hashlib.sha256(FINAL_TEXT.encode("utf-8")).hexdigest()


def test_item_id_content_collision_is_incomplete(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge)
    _item(bridge, text="Different content for the same item ID.")
    _terminal(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "incomplete"
    assert result["reason"] == "item_id_content_collision"
    assert "text" not in result


def test_two_distinct_final_items_return_latest_received_item(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge, item_id="item-final-1")
    _item(bridge, item_id="item-final-2", text="A second final item.")
    _terminal(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert result["item_id"] == "item-final-2"
    assert _text_digest(result) == hashlib.sha256(b"A second final item.").hexdigest()


def test_three_distinct_final_items_return_latest_received_item(tmp_path: Path) -> None:
    bridge, store = _bridge(tmp_path)

    _item(bridge, item_id="item-final-1", text="First final item.")
    _item(bridge, item_id="item-final-2", text="Second final item.")
    _item(bridge, item_id="item-final-3", text="Third final item.")
    _terminal(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)
    with sqlite3.connect(store.database_path) as connection:
        issue_count = connection.execute(
            "SELECT COUNT(*) FROM issues WHERE thread_id=? AND turn_id=? "
            "AND reason='multiple_final_answers'",
            (THREAD_ID, TURN_ID),
        ).fetchone()[0]

    assert result["status"] == "retrieved"
    assert result["item_id"] == "item-final-3"
    assert _text_digest(result) == hashlib.sha256(b"Third final item.").hexdigest()
    assert issue_count == 0


def test_replayed_older_item_does_not_advance_received_order(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge, item_id="item-final-1", text="First final item.")
    _item(bridge, item_id="item-final-2", text="Second final item.")
    _item(bridge, item_id="item-final-1", text="First final item.")
    _terminal(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert result["item_id"] == "item-final-2"
    assert _text_digest(result) == hashlib.sha256(b"Second final item.").hexdigest()


@pytest.mark.asyncio
async def test_app_server_history_order_wins_over_delayed_item_arrival(
    tmp_path: Path, monkeypatch
) -> None:
    store = FinalAnswerStore(tmp_path / "history-order.sqlite3")
    app_server = FakeAppServer()
    bridge = Bridge(
        app_server,
        StateStore(),
        AllowedPathPolicy((str(tmp_path),)),
        final_answer_store=store,
    )

    _item(bridge, item_id="item-generated-newest", text="Newest generated answer.")
    _item(bridge, item_id="item-generated-oldest", text="Oldest generated answer.")
    _item(bridge, item_id="item-generated-middle", text="Middle generated answer.")
    _terminal(bridge)

    def item_for(item_id: str, text: str) -> dict[str, object]:
        return {
            "turnId": TURN_ID,
            "item": {
                "id": item_id,
                "type": "agentMessage",
                "phase": "final_answer",
                "text": text,
            },
        }

    original_request = app_server.request
    history_calls: list[dict[str, object]] = []

    async def request_history(method: str, params: dict[str, object]) -> dict[str, object]:
        if method != "thread/items/list":
            return await original_request(method, params)
        history_calls.append(params)
        if params.get("cursor") is None:
            return {
                "data": [
                    item_for("item-generated-newest", "Newest generated answer."),
                    item_for("item-generated-middle", "Middle generated answer."),
                ],
                "nextCursor": "older-items",
            }
        return {
            "data": [item_for("item-generated-oldest", "Oldest generated answer.")],
            "nextCursor": None,
        }

    monkeypatch.setattr(app_server, "request", request_history)

    result = await bridge.final_answer_async(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert result["item_id"] == "item-generated-newest"
    assert _text_digest(result) == hashlib.sha256(b"Newest generated answer.").hexdigest()
    assert history_calls == [
        {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "sortDirection": "desc",
            "limit": 100,
        },
        {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "sortDirection": "desc",
            "limit": 100,
            "cursor": "older-items",
        },
    ]


@pytest.mark.asyncio
async def test_unavailable_app_server_order_uses_received_order(tmp_path: Path) -> None:
    store = FinalAnswerStore(tmp_path / "history-fallback.sqlite3")
    app_server = FakeAppServer()
    bridge = Bridge(
        app_server,
        StateStore(),
        AllowedPathPolicy((str(tmp_path),)),
        final_answer_store=store,
    )
    _item(bridge, item_id="item-final-1", text="First received answer.")
    _item(bridge, item_id="item-final-2", text="Second received answer.")
    _terminal(bridge)

    result = await bridge.final_answer_async(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert result["item_id"] == "item-final-2"
    assert _text_digest(result) == hashlib.sha256(b"Second received answer.").hexdigest()


def test_request_thread_or_turn_mismatch_never_returns_other_text(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge)
    _terminal(bridge)

    other_thread = bridge.final_answer("thread-final-2", TURN_ID)
    other_turn = bridge.final_answer(THREAD_ID, "turn-final-2")

    assert other_thread["status"] == "unavailable"
    assert other_thread["thread_id"] == "thread-final-2"
    assert other_turn["status"] == "unavailable"
    assert other_turn["turn_id"] == "turn-final-2"
    assert "text" not in other_thread
    assert "text" not in other_turn


@pytest.mark.parametrize(
    ("terminal_status", "reason"),
    [
        ("failed", "turn_failed"),
        ("interrupted", "turn_interrupted"),
        ("unknown", "turn_terminal_status_unknown"),
        ("inProgress", "turn_terminal_status_unknown"),
    ],
)
def test_non_completed_terminal_status_never_returns_text(
    tmp_path: Path, terminal_status: str, reason: str
) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge)
    _terminal(bridge, terminal_status)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "incomplete"
    assert result["reason"] == reason
    assert "text" not in result


def test_terminal_before_final_item_is_supported_without_guessing(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _terminal(bridge)
    before_item = bridge.final_answer(THREAD_ID, TURN_ID)
    _item(bridge)
    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert before_item["status"] == "unavailable"
    assert before_item["reason"] == "no_confirmed_final_answer"
    assert result["status"] == "retrieved"
    assert _text_digest(result) == hashlib.sha256(FINAL_TEXT.encode("utf-8")).hexdigest()


def test_interrupted_turn_does_not_mix_with_completed_new_turn(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge, turn_id="turn-final-interrupted", item_id="item-old")
    _terminal(bridge, "interrupted", turn_id="turn-final-interrupted")
    _item(bridge, turn_id="turn-final-new", item_id="item-new", text="New turn answer.")
    _terminal(bridge, turn_id="turn-final-new")

    interrupted = bridge.final_answer(THREAD_ID, "turn-final-interrupted")
    new_turn = bridge.final_answer(THREAD_ID, "turn-final-new")

    assert interrupted["status"] == "incomplete"
    assert interrupted["reason"] == "turn_interrupted"
    assert "text" not in interrupted
    assert new_turn["status"] == "retrieved"
    assert new_turn["item_id"] == "item-new"
    assert _text_digest(new_turn) == hashlib.sha256(b"New turn answer.").hexdigest()


def test_utf16_size_boundary_is_exact_and_oversize_is_not_truncated(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)
    exact_boundary = "🙂" * (MAX_FINAL_ANSWER_UTF16_CODE_UNITS // 2)

    _item(bridge, text=exact_boundary)
    _terminal(bridge)
    accepted = bridge.final_answer(THREAD_ID, TURN_ID)

    assert accepted["status"] == "retrieved"
    assert isinstance(accepted.get("text"), str)
    assert len(accepted["text"].encode("utf-16-le")) // 2 == MAX_FINAL_ANSWER_UTF16_CODE_UNITS

    oversized_bridge, _store = _bridge(tmp_path, tmp_path / "oversized.sqlite3")
    _item(oversized_bridge, text=exact_boundary + "🙂")
    _terminal(oversized_bridge)
    rejected = oversized_bridge.final_answer(THREAD_ID, TURN_ID)

    assert rejected["status"] == "incomplete"
    assert rejected["reason"] == "final_answer_too_large"
    assert "text" not in rejected


def test_restart_preserves_final_text_and_terminal_evidence(tmp_path: Path) -> None:
    database_path = tmp_path / "persistent.sqlite3"
    first_bridge, _first_store = _bridge(tmp_path, database_path)
    _item(first_bridge)
    _terminal(first_bridge)

    restarted_bridge, _restarted_store = _bridge(tmp_path, database_path)
    result = restarted_bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert _text_digest(result) == hashlib.sha256(FINAL_TEXT.encode("utf-8")).hexdigest()


def test_restart_preserves_received_order_for_multiple_candidates(tmp_path: Path) -> None:
    database_path = tmp_path / "persistent-order.sqlite3"
    first_bridge, _first_store = _bridge(tmp_path, database_path)
    _item(first_bridge, item_id="item-final-1", text="First persisted answer.")
    _item(first_bridge, item_id="item-final-2", text="Second persisted answer.")
    _terminal(first_bridge)

    restarted_bridge, _restarted_store = _bridge(tmp_path, database_path)
    result = restarted_bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert result["item_id"] == "item-final-2"
    assert _text_digest(result) == hashlib.sha256(b"Second persisted answer.").hexdigest()


def test_invalid_event_turn_binding_is_ignored(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _terminal(bridge, event_turn_id="another-turn")
    _item(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "pending"
    assert result["reason"] == "turn_terminal_not_observed"
    assert "text" not in result


def test_invalid_final_text_is_incomplete_and_not_exposed(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge, text={"unexpected": "value"})
    _terminal(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "incomplete"
    assert result["reason"] == "invalid_final_answer_text"
    assert "text" not in result


@pytest.mark.parametrize("item_id", ["../outside", "x" * (MAX_IDENTIFIER_UTF16_CODE_UNITS + 1)])
def test_unrecognized_item_identifier_is_ignored(tmp_path: Path, item_id: str) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge, item_id=item_id)
    _terminal(bridge)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "unavailable"
    assert result["reason"] == "no_confirmed_final_answer"
    assert "text" not in result


def test_conflicting_terminal_evidence_is_incomplete(tmp_path: Path) -> None:
    bridge, _store = _bridge(tmp_path)

    _item(bridge)
    _terminal(bridge, "completed")
    _terminal(bridge, "failed")

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "incomplete"
    assert result["reason"] == "terminal_status_conflict"
    assert "text" not in result


def test_unreadable_storage_returns_safe_unavailable_result(tmp_path: Path) -> None:
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("placeholder", encoding="utf-8")
    bridge, _store = _bridge(tmp_path, parent_file / "answers.sqlite3")

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "unavailable"
    assert result["reason"] == "storage_unavailable"
    assert "text" not in result


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (
            {
                "thread_id": "another-thread",
                "turn_id": TURN_ID,
                "status": "retrieved",
                "text": "never return",
            },
            "stored_identity_mismatch",
        ),
        (
            {
                "thread_id": THREAD_ID,
                "turn_id": TURN_ID,
                "status": {"unexpected": "shape"},
                "text": "never return",
            },
            "stored_result_invalid",
        ),
    ],
)
def test_local_store_response_identity_and_status_are_validated(
    tmp_path: Path, monkeypatch, response: dict[str, object], reason: str
) -> None:
    bridge, store = _bridge(tmp_path)
    monkeypatch.setattr(store, "read", lambda _thread_id, _turn_id: response)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "incomplete"
    assert result["reason"] == reason
    assert result["thread_id"] == THREAD_ID
    assert result["turn_id"] == TURN_ID
    assert "text" not in result


def test_corrupt_storage_returns_safe_unavailable_result(tmp_path: Path) -> None:
    database_path = tmp_path / "corrupt.sqlite3"
    database_path.write_bytes(b"not a sqlite database")
    bridge, _store = _bridge(tmp_path, database_path)

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "unavailable"
    assert result["reason"] == "storage_unavailable"
    assert "text" not in result


def test_capture_failure_never_logs_completion_text(tmp_path: Path, monkeypatch) -> None:
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("placeholder", encoding="utf-8")
    bridge, _store = _bridge(tmp_path, parent_file / "answers.sqlite3")
    logged: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        "codex_bridge.bridge.log_event",
        lambda name, **values: logged.append((name, values)),
    )

    _item(bridge)

    def contains_text(value: object) -> bool:
        if isinstance(value, str):
            return value == FINAL_TEXT or FINAL_TEXT in value
        if isinstance(value, dict):
            return any(contains_text(key) or contains_text(item) for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(contains_text(item) for item in value)
        return False

    assert not any(contains_text(entry) for entry in logged), "completion text appeared in logs"


@pytest.mark.asyncio
async def test_async_storage_failure_is_unavailable_and_never_logs_answer_text(
    tmp_path: Path, monkeypatch
) -> None:
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("placeholder", encoding="utf-8")
    bridge, _store = _bridge(tmp_path, parent_file / "answers.sqlite3")
    logged: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        "codex_bridge.bridge.log_event",
        lambda name, **values: logged.append((name, values)),
    )
    final_event = {
        "method": "item/completed",
        "params": {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "item": {
                "id": "item-final-1",
                "type": "agentMessage",
                "phase": "final_answer",
                "text": FINAL_TEXT,
            },
        },
    }
    terminal_event = {
        "method": "turn/completed",
        "params": {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "turn": {"id": TURN_ID, "status": "completed"},
        },
    }

    await bridge.handle_notification_async(final_event)
    await bridge.handle_notification_async(terminal_event)
    result = await bridge.final_answer_async(THREAD_ID, TURN_ID)
    await bridge.drain_final_answer_writes(close=True)

    def contains_answer(value: object) -> bool:
        if isinstance(value, str):
            return FINAL_TEXT in value
        if isinstance(value, dict):
            return any(contains_answer(key) or contains_answer(item) for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(contains_answer(item) for item in value)
        return False

    assert result["status"] == "unavailable"
    assert result["reason"] == "storage_unavailable"
    assert "text" not in result
    assert not contains_answer(logged), "completion text appeared in logs"


def test_retention_turn_limit_prunes_oldest_turn(tmp_path: Path) -> None:
    now = [1_800_000_000.0]
    store = FinalAnswerStore(
        tmp_path / "turn-cap.sqlite3", clock=lambda: now[0], max_retained_turns=1
    )
    bridge = Bridge(
        FakeAppServer(),
        StateStore(),
        AllowedPathPolicy((str(tmp_path),)),
        final_answer_store=store,
    )
    _item(bridge)
    _terminal(bridge)
    now[0] += 1
    _item(bridge, turn_id="turn-final-2")

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "unavailable"
    assert result["reason"] == "no_confirmed_final_answer"
    assert "text" not in result


def test_retention_payload_cap_prunes_oldest_answer(tmp_path: Path) -> None:
    now = [1_800_000_000.0]
    store = FinalAnswerStore(
        tmp_path / "payload-cap.sqlite3",
        clock=lambda: now[0],
        max_retained_text_bytes=8,
    )
    bridge = Bridge(
        FakeAppServer(),
        StateStore(),
        AllowedPathPolicy((str(tmp_path),)),
        final_answer_store=store,
    )
    _item(bridge, text="12345678")
    _terminal(bridge)
    now[0] += 1
    _item(bridge, turn_id="turn-final-2", text="abcdefgh")
    _terminal(bridge, turn_id="turn-final-2")

    first = bridge.final_answer(THREAD_ID, TURN_ID)
    second = bridge.final_answer(THREAD_ID, "turn-final-2")

    assert first["status"] == "unavailable"
    assert first["reason"] == "no_confirmed_final_answer"
    assert second["status"] == "retrieved"
    assert _text_digest(second) == hashlib.sha256(b"abcdefgh").hexdigest()


def test_concurrent_duplicate_capture_remains_idempotent(tmp_path: Path) -> None:
    store = FinalAnswerStore(tmp_path / "concurrent.sqlite3")

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [
            executor.submit(
                store.record_final_answer,
                THREAD_ID,
                TURN_ID,
                "item-final-1",
                FINAL_TEXT,
            )
            for _ in range(12)
        ]
        for future in futures:
            future.result(timeout=10)
    store.record_terminal(THREAD_ID, TURN_ID, "completed")

    result = store.read(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert _text_digest(result) == hashlib.sha256(FINAL_TEXT.encode("utf-8")).hexdigest()


def test_default_storage_uses_user_specific_bridge_state_directory(tmp_path: Path) -> None:
    actual = default_final_answer_database_path(
        {"LOCALAPPDATA": str(tmp_path / "local")}, platform="win32", home=tmp_path
    )

    assert actual == tmp_path / "local" / "CodexBridge" / "final-answers.sqlite3"


def test_retention_expires_old_turns(tmp_path: Path) -> None:
    now = [1_800_000_000.0]
    store = FinalAnswerStore(tmp_path / "retention.sqlite3", clock=lambda: now[0])
    bridge = Bridge(
        FakeAppServer(),
        StateStore(),
        AllowedPathPolicy((str(tmp_path),)),
        final_answer_store=store,
    )
    _item(bridge)
    _terminal(bridge)

    now[0] += 31 * 24 * 60 * 60
    _item(bridge, turn_id="turn-final-2")

    result = bridge.final_answer(THREAD_ID, TURN_ID)

    assert result["status"] == "unavailable"
    assert result["reason"] == "no_confirmed_final_answer"
    assert "text" not in result


def test_read_of_missing_store_does_not_create_database(tmp_path: Path) -> None:
    database_path = tmp_path / "not-yet-created.sqlite3"
    store = FinalAnswerStore(database_path)

    result = store.read(THREAD_ID, TURN_ID)

    assert result["status"] == "unavailable"
    assert result["reason"] == "no_confirmed_final_answer"
    assert not database_path.exists()


def test_read_uses_no_immediate_write_transaction(tmp_path: Path, monkeypatch) -> None:
    database_path = tmp_path / "read-only.sqlite3"
    store = FinalAnswerStore(database_path)
    store.record_final_answer(THREAD_ID, TURN_ID, "item-final-1", FINAL_TEXT)
    store.record_terminal(THREAD_ID, TURN_ID, "completed")
    traced_statements: list[str] = []
    original_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(traced_statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced_connect)

    result = store.read(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert not any(
        statement.upper().startswith("BEGIN IMMEDIATE") for statement in traced_statements
    )


@pytest.mark.asyncio
async def test_async_notification_persistence_does_not_block_event_loop(
    tmp_path: Path, monkeypatch
) -> None:
    bridge, store = _bridge(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    original_record = store.record_final_answer

    def blocked_record(thread_id: str, turn_id: str, item_id: str, text: object) -> None:
        entered.set()
        release.wait(timeout=2)
        original_record(thread_id, turn_id, item_id, text)

    monkeypatch.setattr(store, "record_final_answer", blocked_record)
    event = {
        "method": "item/completed",
        "params": {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "item": {
                "id": "item-final-1",
                "type": "agentMessage",
                "phase": "final_answer",
                "text": FINAL_TEXT,
            },
        },
    }
    handler = asyncio.create_task(bridge.handle_notification_async(event))
    release_timer = threading.Timer(0.5, release.set)
    release_timer.start()
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), timeout=1.2)
        loop = asyncio.get_running_loop()
        pulse = loop.create_future()
        loop.call_later(0.02, pulse.set_result, True)
        assert await asyncio.wait_for(pulse, timeout=0.15)
        assert not release.is_set()
    finally:
        release.set()
        release_timer.cancel()
        await handler
        await bridge.drain_final_answer_writes(close=True)


@pytest.mark.asyncio
async def test_async_final_item_precedes_terminal_and_confirmed_read(
    tmp_path: Path, monkeypatch
) -> None:
    bridge, store = _bridge(tmp_path)
    persisted_order: list[str] = []
    original_item_record = store.record_final_answer
    original_terminal_record = store.record_terminal

    def record_item(thread_id: str, turn_id: str, item_id: str, text: object) -> None:
        persisted_order.append("item")
        original_item_record(thread_id, turn_id, item_id, text)

    def record_terminal(thread_id: str, turn_id: str, status: str) -> None:
        persisted_order.append("terminal")
        original_terminal_record(thread_id, turn_id, status)

    monkeypatch.setattr(store, "record_final_answer", record_item)
    monkeypatch.setattr(store, "record_terminal", record_terminal)
    final_event = {
        "method": "item/completed",
        "params": {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "item": {
                "id": "item-final-1",
                "type": "agentMessage",
                "phase": "final_answer",
                "text": FINAL_TEXT,
            },
        },
    }
    terminal_event = {
        "method": "turn/completed",
        "params": {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "turn": {"id": TURN_ID, "status": "completed"},
        },
    }

    await bridge.handle_notification_async(final_event)
    await bridge.handle_notification_async(final_event)
    await bridge.handle_notification_async(terminal_event)
    result = await bridge.final_answer_async(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert result["thread_id"] == THREAD_ID
    assert result["turn_id"] == TURN_ID
    assert _text_digest(result) == hashlib.sha256(FINAL_TEXT.encode("utf-8")).hexdigest()
    assert persisted_order == ["item", "item", "terminal"]
    await bridge.drain_final_answer_writes(close=True)


@pytest.mark.asyncio
async def test_shutdown_drain_completes_queued_writes_after_waiter_cancel(
    tmp_path: Path, monkeypatch
) -> None:
    bridge, store = _bridge(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    original_record = store.record_final_answer

    def blocked_record(thread_id: str, turn_id: str, item_id: str, text: object) -> None:
        entered.set()
        release.wait(timeout=2)
        original_record(thread_id, turn_id, item_id, text)

    monkeypatch.setattr(store, "record_final_answer", blocked_record)
    final_event = {
        "method": "item/completed",
        "params": {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "item": {
                "id": "item-final-1",
                "type": "agentMessage",
                "phase": "final_answer",
                "text": FINAL_TEXT,
            },
        },
    }
    terminal_event = {
        "method": "turn/completed",
        "params": {
            "threadId": THREAD_ID,
            "turnId": TURN_ID,
            "turn": {"id": TURN_ID, "status": "completed"},
        },
    }
    await bridge.handle_notification_async(final_event)
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), timeout=1.2)
        await bridge.handle_notification_async(terminal_event)
        drain = asyncio.create_task(bridge.drain_final_answer_writes(close=True))
        await asyncio.sleep(0.02)
        assert not drain.done()
        drain.cancel()
        with pytest.raises(asyncio.CancelledError):
            await drain
    finally:
        release.set()
    await bridge.drain_final_answer_writes(close=True)

    result = await bridge.final_answer_async(THREAD_ID, TURN_ID)

    assert result["status"] == "retrieved"
    assert _text_digest(result) == hashlib.sha256(FINAL_TEXT.encode("utf-8")).hexdigest()
    assert bridge._final_answer_writer_closed


@pytest.mark.asyncio
async def test_final_answer_queue_is_bounded_and_applies_backpressure(
    tmp_path: Path, monkeypatch
) -> None:
    bridge, store = _bridge(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    original_record = store.record_final_answer

    def blocked_first_record(thread_id: str, turn_id: str, item_id: str, text: object) -> None:
        if turn_id == "turn-queue-1":
            entered.set()
            release.wait(timeout=3)
        original_record(thread_id, turn_id, item_id, text)

    monkeypatch.setattr(store, "record_final_answer", blocked_first_record)

    def event_for(index: int) -> dict[str, object]:
        turn_id = f"turn-queue-{index}"
        return {
            "method": "item/completed",
            "params": {
                "threadId": THREAD_ID,
                "turnId": turn_id,
                "item": {
                    "id": f"item-queue-{index}",
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "text": FINAL_TEXT,
                },
            },
        }

    await bridge.handle_notification_async(event_for(1))
    assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), timeout=1.2)
    for index in range(2, 2 + bridge._final_answer_write_queue.maxsize):
        await bridge.handle_notification_async(event_for(index))

    queue = bridge._final_answer_write_queue
    assert queue is not None
    assert queue.maxsize > 0
    assert queue.qsize() == queue.maxsize
    overflow_handler = asyncio.create_task(
        bridge.handle_notification_async(event_for(queue.maxsize + 2))
    )
    await asyncio.sleep(0.02)
    backpressured = not overflow_handler.done()
    assert queue.qsize() == queue.maxsize
    overflow_handler.cancel()
    with pytest.raises(asyncio.CancelledError):
        await overflow_handler

    release.set()
    await bridge.drain_final_answer_writes(close=True)
    result = await bridge.final_answer_async(THREAD_ID, f"turn-queue-{queue.maxsize + 2}")

    assert backpressured
    assert result["status"] == "pending"
    assert "text" not in result
