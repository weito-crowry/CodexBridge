from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from codex_bridge.workflows.d6_node_observation import open_d6_node_observation_attempt
from codex_bridge.workflows.interpreter import _InterpreterEvent


def _root_identity(run_id: str, workflow_id: str) -> dict[str, Any]:
    return {
        "execution_kind": "d6-root-v1",
        "run_id": run_id,
        "workflow_id": workflow_id,
        "definition_id": "definition-root",
        "definition_revision": 1,
        "binding_digest": "a" * 64,
        "root_request_digest": "b" * 64,
        "graph_sha256": "c" * 64,
    }


def _open_attempt(run_directory: Path):
    run_id = run_directory.name
    workflow_id = "workflow-root"
    return open_d6_node_observation_attempt(
        run_directory,
        root_run_id=run_id,
        root_workflow_id=workflow_id,
        request_digest="b" * 64,
        graph_sha256="c" * 64,
        execution_identity=_root_identity(run_id, workflow_id),
        invocation_sha256=None,
        max_tasks=100,
    )


def test_d6_node_observation_journal_appends_value_only_attempt_and_task_events(
    tmp_path: Path,
) -> None:
    run_directory = tmp_path / "run-node-journal"
    run_directory.mkdir()
    attempt = _open_attempt(run_directory)

    assert attempt.disabled_reason is None
    assert attempt.attempt_id is not None
    attempt.observe(
        _InterpreterEvent(
            "task_started",
            node_id="/do/0/step",
            operation="set",
            iteration_vector=(1, 2),
            task_ordinal=3,
        )
    )
    attempt.observe(
        _InterpreterEvent(
            "task_completed",
            node_id="/do/0/step",
            operation="set",
            iteration_vector=(1, 2),
            task_ordinal=3,
        )
    )
    attempt.attempt_returned()
    attempt.close()

    database = run_directory / "d6-node-observations.sqlite"
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
        binding = connection.execute(
            "SELECT root_run_id, root_workflow_id, request_digest, graph_sha256 "
            "FROM root_binding WHERE singleton=1"
        ).fetchone()
        attempts = connection.execute(
            "SELECT attempt_id, execution_id, workflow_id, definition_id, "
            "definition_revision, binding_digest, invocation_sha256, created_at FROM attempts"
        ).fetchall()
        events = connection.execute(
            "SELECT event_id, attempt_id, sequence, kind, node_pointer, "
            "iteration_vector_json, task_ordinal, operation, failure_phase "
            "FROM events ORDER BY event_id"
        ).fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE attempts SET created_at='changed' WHERE attempt_id=?", (attempt.attempt_id,)
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM events WHERE attempt_id=?", (attempt.attempt_id,))

    assert binding == (run_directory.name, "workflow-root", "b" * 64, "c" * 64)
    assert len(attempts) == 1
    assert attempts[0][:7] == (
        attempt.attempt_id,
        run_directory.name,
        "workflow-root",
        "definition-root",
        1,
        "a" * 64,
        None,
    )
    assert [row[3] for row in events] == [
        "attempt_started",
        "task_started",
        "task_completed",
        "attempt_returned",
    ]
    assert [row[2] for row in events] == [1, 2, 3, 4]
    assert [row[0] for row in events] == sorted(row[0] for row in events)
    assert events[1][4:8] == ("/do/0/step", "[1,2]", 3, "set")
    assert events[2][4:8] == ("/do/0/step", "[1,2]", 3, "set")
    journal_bytes = database.read_bytes()
    assert b"PRIVATE-JOURNAL-PAYLOAD" not in journal_bytes


def test_d6_node_observation_journal_v2_appends_typed_loop_branch_and_control_events(
    tmp_path: Path,
) -> None:
    run_directory = tmp_path / "run-node-journal-v2"
    run_directory.mkdir()
    attempt = _open_attempt(run_directory)

    attempt.observe(
        _InterpreterEvent(
            "iteration_started",
            node_id="/do/0/loop",
            operation="do",
            iteration_vector=(1, 2),
            task_ordinal=3,
            loop_mode="while",
        )
    )
    attempt.observe(
        _InterpreterEvent(
            "branch_selected",
            node_id="/do/0/loop/do/1/route",
            operation="switch",
            iteration_vector=(1, 2),
            task_ordinal=5,
            branch_class="jump",
            target_node_pointer="/do/0/loop/do/3/finish",
        )
    )
    attempt.observe(
        _InterpreterEvent(
            "iteration_controlled",
            node_id="/do/0/loop",
            operation="do",
            iteration_vector=(1, 2),
            task_ordinal=3,
            loop_mode="while",
            control_kind="break",
            target_loop_pointer="/do/0/loop",
            propagated=False,
        )
    )
    attempt.observe(
        _InterpreterEvent(
            "loop_terminated",
            node_id="/do/0/loop",
            operation="do",
            iteration_vector=(1,),
            task_ordinal=3,
            loop_mode="while",
            termination="break",
            control_kind="break",
            target_loop_pointer="/do/0/loop",
        )
    )
    attempt.attempt_returned()
    attempt.close()

    with sqlite3.connect(run_directory / "d6-node-observations.sqlite") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
        rows = connection.execute(
            "SELECT kind, node_pointer, iteration_vector_json, task_ordinal, operation, "
            "branch_class, case_index, target_node_pointer, loop_mode, control_kind, "
            "target_loop_pointer, termination, propagated FROM events ORDER BY event_id"
        ).fetchall()

    assert [row[0] for row in rows] == [
        "attempt_started",
        "iteration_started",
        "branch_selected",
        "iteration_controlled",
        "loop_terminated",
        "attempt_returned",
    ]
    assert rows[1][1:5] == ("/do/0/loop", "[1,2]", 3, "do")
    assert rows[1][8] == "while"
    assert rows[2][5:9] == (
        "jump",
        None,
        "/do/0/loop/do/3/finish",
        None,
    )
    assert rows[3][9:13] == ("break", "/do/0/loop", None, 0)
    assert rows[4][8:13] == ("while", "break", "/do/0/loop", "break", None)


def test_d6_node_observation_v1_journal_is_preserved_and_not_migrated(
    tmp_path: Path,
) -> None:
    run_directory = tmp_path / "run-node-journal-v1"
    run_directory.mkdir()
    database = run_directory / "d6-node-observations.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version=1")
        connection.execute(
            "CREATE TABLE root_binding (singleton INTEGER PRIMARY KEY, root_run_id TEXT)"
        )
        connection.execute("INSERT INTO root_binding(singleton, root_run_id) VALUES (1, 'v1')")
        connection.execute(
            "CREATE TABLE journal_meta (singleton INTEGER PRIMARY KEY, event_count INTEGER)"
        )
        connection.execute("INSERT INTO journal_meta(singleton, event_count) VALUES (1, 2)")
        connection.execute("CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO attempts(attempt_id) VALUES ('c1-attempt')")
        connection.execute(
            "CREATE TABLE events (event_id INTEGER PRIMARY KEY, attempt_id TEXT, "
            "sequence INTEGER, kind TEXT, node_pointer TEXT, iteration_vector_json TEXT, "
            "task_ordinal INTEGER, operation TEXT, failure_phase TEXT)"
        )
        connection.execute(
            "INSERT INTO events VALUES (1, 'c1-attempt', 1, 'attempt_started', NULL, NULL, "
            "NULL, NULL, NULL)"
        )
        connection.execute(
            "INSERT INTO events VALUES (2, 'c1-attempt', 2, 'task_started', '/do/0/step', "
            "'[]', 1, 'set', NULL)"
        )
    original = database.read_bytes()

    attempt = _open_attempt(run_directory)
    attempt.observe(
        _InterpreterEvent(
            "task_started",
            node_id="/do/0/step",
            operation="set",
            iteration_vector=(),
            task_ordinal=1,
        )
    )
    attempt.close()

    assert attempt.disabled_reason == "unsupported_schema"
    assert database.read_bytes() == original
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone() == (2,)


def test_d6_node_observation_writer_disables_at_event_capacity(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    from codex_bridge.workflows import d6_node_observation

    run_directory = tmp_path / "run-node-capacity"
    run_directory.mkdir()
    monkeypatch.setattr(d6_node_observation, "MAX_NODE_EVENTS", 1)
    attempt = _open_attempt(run_directory)
    assert attempt.disabled_reason is None

    attempt.observe(
        _InterpreterEvent(
            "task_started",
            node_id="/do/0/step",
            operation="set",
            iteration_vector=(),
            task_ordinal=1,
        )
    )
    attempt.attempt_returned()
    attempt.close()

    assert attempt.disabled_reason == "capacity_events"
    with sqlite3.connect(run_directory / "d6-node-observations.sqlite") as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone() == (1,)
        assert connection.execute("SELECT kind FROM events").fetchone() == ("attempt_started",)


def test_d6_node_observation_writer_disables_when_journal_is_locked(
    tmp_path: Path,
) -> None:
    run_directory = tmp_path / "run-node-lock"
    run_directory.mkdir()
    initial = _open_attempt(run_directory)
    initial.close()
    blocker = sqlite3.connect(
        run_directory / "d6-node-observations.sqlite",
        timeout=0.1,
        isolation_level=None,
    )
    blocker.execute("BEGIN IMMEDIATE")
    try:
        blocked = _open_attempt(run_directory)
        assert blocked.disabled_reason == "journal_busy"
        blocked.close()
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    with sqlite3.connect(run_directory / "d6-node-observations.sqlite") as connection:
        assert connection.execute("SELECT COUNT(*) FROM attempts").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone() == (1,)


def test_d6_node_observation_writer_does_not_replace_unsafe_journal_path(
    tmp_path: Path,
) -> None:
    run_directory = tmp_path / "run-node-unsafe"
    run_directory.mkdir()
    journal = run_directory / "d6-node-observations.sqlite"
    journal.mkdir()
    target = journal / "user-file"
    target.write_bytes(b"leave unchanged")

    attempt = _open_attempt(run_directory)
    attempt.close()

    assert attempt.disabled_reason == "journal_path_unsafe"
    assert target.read_bytes() == b"leave unchanged"
    assert sorted(path.name for path in journal.iterdir()) == ["user-file"]
