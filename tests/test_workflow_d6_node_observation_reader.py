from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from codex_bridge.workflows.d6_native_executor import _root_execution_identity
from codex_bridge.workflows.d6_node_observation import open_d6_node_observation_attempt
from codex_bridge.workflows.d6_node_observation_reader import (
    read_d6_node_observation_journal_v1,
)
from codex_bridge.workflows.d6_tree_projection import (
    D6RootWorkerObservationV1,
    project_d6_tree_status,
)
from codex_bridge.workflows.interpreter import _InterpreterEvent
from codex_bridge.workflows.strict_executor import _pinned_task_map
from tests.test_workflow_d6_i3a_native_child_execution import (
    _make_fixture,
    _reopen_snapshot_and_ledger,
)

_C1_SCHEMA_V1 = (
    "CREATE TABLE journal_meta ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), "
    "event_count INTEGER NOT NULL CHECK(event_count >= 0)"
    ")",
    "CREATE TABLE root_binding ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), "
    "root_run_id TEXT NOT NULL, root_workflow_id TEXT NOT NULL, "
    "request_digest TEXT NOT NULL, graph_sha256 TEXT NOT NULL"
    ")",
    "CREATE TABLE attempts ("
    "attempt_id TEXT PRIMARY KEY, execution_id TEXT NOT NULL, workflow_id TEXT NOT NULL, "
    "definition_id TEXT NOT NULL, definition_revision INTEGER NOT NULL, "
    "binding_digest TEXT NOT NULL, invocation_sha256 TEXT NULL, created_at TEXT NOT NULL"
    ")",
    "CREATE TABLE events ("
    "event_id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL, "
    "sequence INTEGER NOT NULL CHECK(sequence >= 1), kind TEXT NOT NULL, "
    "node_pointer TEXT NULL, iteration_vector_json TEXT NULL, task_ordinal INTEGER NULL, "
    "operation TEXT NULL, failure_phase TEXT NULL, observed_at TEXT NOT NULL, "
    "UNIQUE(attempt_id, sequence), "
    "FOREIGN KEY(attempt_id) REFERENCES attempts(attempt_id), "
    "CHECK(kind IN ('attempt_started','attempt_returned','attempt_raised',"
    "'task_started','task_completed','task_failed')), "
    "CHECK(node_pointer IS NULL OR length(node_pointer) BETWEEN 1 AND 2048), "
    "CHECK(iteration_vector_json IS NULL OR length(iteration_vector_json) <= 1024), "
    "CHECK(task_ordinal IS NULL OR task_ordinal BETWEEN 1 AND 1000000), "
    "CHECK(operation IS NULL OR operation IN ('call','do','for','set','switch')), "
    "CHECK(failure_phase IS NULL OR failure_phase IN ('input','operation','output','export'))"
    ")",
    "CREATE INDEX idx_attempts_execution_id ON attempts(execution_id)",
    "CREATE INDEX idx_events_attempt_sequence ON events(attempt_id, sequence)",
    "CREATE TRIGGER journal_binding_immutable_update BEFORE UPDATE ON root_binding "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER journal_binding_immutable_delete BEFORE DELETE ON root_binding "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER attempts_append_only_update BEFORE UPDATE ON attempts "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER attempts_append_only_delete BEFORE DELETE ON attempts "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER events_append_only_update BEFORE UPDATE ON events "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
    "CREATE TRIGGER events_append_only_delete BEFORE DELETE ON events "
    "BEGIN SELECT RAISE(ABORT, 'append only'); END",
)


def _unstarted_fixture(tmp_path: Path):
    _run_id, _workflow_id, root_text, bootstrap_text, _revisions = _make_fixture(
        tmp_path / "run", with_variables=True
    )
    root = Path(root_text)
    snapshot, ledger = _reopen_snapshot_and_ledger(root, Path(bootstrap_text))
    return root, snapshot, ledger


def _root_task(snapshot) -> tuple[str, str]:
    manifest = snapshot.context.manifest
    revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
    task_map = _pinned_task_map(revision.definition)
    return next(
        (pointer, task[1])
        for pointer, task in task_map.items()
        if not any(
            pointer.startswith(f"{loop_pointer}/do/")
            for loop_pointer, loop in task_map.items()
            if loop[1] == "for"
        )
    )


def _write_root_v2_attempt(
    snapshot,
    *,
    event_type: str = "task_completed",
    task_count: int = 1,
) -> None:
    manifest = snapshot.context.manifest
    revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
    identity = _root_execution_identity(revision, manifest)
    first_task = _root_task(snapshot)
    tasks = [first_task]
    if task_count > 1:
        loop_pointers = {
            pointer
            for pointer, task in _pinned_task_map(revision.definition).items()
            if task[1] == "for"
        }
        tasks.extend(
            (pointer, task[1])
            for pointer, task in _pinned_task_map(revision.definition).items()
            if pointer != first_task[0]
            and not any(pointer.startswith(f"{loop}/do/") for loop in loop_pointers)
        )
        tasks = tasks[:task_count]
    attempt = open_d6_node_observation_attempt(
        snapshot.directory.parent,
        root_run_id=manifest.run_id,
        root_workflow_id=manifest.workflow_id,
        request_digest=manifest.request_digest,
        graph_sha256=manifest.graph_sha256,
        execution_identity=identity,
        invocation_sha256=None,
        max_tasks=manifest.max_tasks,
    )
    assert attempt.disabled_reason is None
    for ordinal, (node_pointer, operation) in enumerate(tasks, start=1):
        attempt.observe(
            _InterpreterEvent(
                "task_started",
                node_id=node_pointer,
                operation=operation,
                iteration_vector=(),
                task_ordinal=ordinal,
            )
        )
        if event_type == "task_completed":
            attempt.observe(
                _InterpreterEvent(
                    "task_completed",
                    node_id=node_pointer,
                    operation=operation,
                    iteration_vector=(),
                    task_ordinal=ordinal,
                )
            )
    if event_type == "task_completed":
        attempt.attempt_returned()
    attempt.close()


def _write_c1_journal(snapshot) -> tuple[Path, bytes]:
    manifest = snapshot.context.manifest
    revision = snapshot.revision(manifest.definition_id, manifest.definition_revision)
    identity = _root_execution_identity(revision, manifest)
    node_pointer, operation = _root_task(snapshot)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"
    attempt_id = str(uuid4())
    created_at = datetime.now(UTC).isoformat(timespec="microseconds")
    event_times = [created_at] + [
        datetime.now(UTC).isoformat(timespec="microseconds") for _ in range(3)
    ]
    with sqlite3.connect(database) as connection:
        for statement in _C1_SCHEMA_V1:
            connection.execute(statement)
        connection.execute("PRAGMA user_version=1")
        connection.execute("INSERT INTO journal_meta VALUES (1, 4)")
        connection.execute(
            "INSERT INTO root_binding VALUES (1, ?, ?, ?, ?)",
            (
                manifest.run_id,
                manifest.workflow_id,
                manifest.request_digest,
                manifest.graph_sha256,
            ),
        )
        connection.execute(
            "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (
                attempt_id,
                identity["run_id"],
                identity["workflow_id"],
                identity["definition_id"],
                identity["definition_revision"],
                identity["binding_digest"],
                created_at,
            ),
        )
        events = (
            ("attempt_started", None, None, None, None, None, event_times[0]),
            ("task_started", node_pointer, "[]", 1, operation, None, event_times[1]),
            ("task_completed", node_pointer, "[]", 1, operation, None, event_times[2]),
            ("attempt_returned", None, None, None, None, None, event_times[3]),
        )
        connection.executemany(
            "INSERT INTO events(attempt_id, sequence, kind, node_pointer, "
            "iteration_vector_json, task_ordinal, operation, failure_phase, observed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (attempt_id, sequence, kind, pointer, vector, ordinal, op, phase, observed)
                for sequence, (kind, pointer, vector, ordinal, op, phase, observed) in enumerate(
                    events, start=1
                )
            ],
        )
        connection.commit()
    return database, database.read_bytes()


def test_reader_projects_c1_schema_without_migrating_it(tmp_path: Path) -> None:
    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    database, before = _write_c1_journal(snapshot)

    evidence = read_d6_node_observation_journal_v1(snapshot, ())

    assert evidence.summary.schema_version == 1
    assert evidence.summary.coverage == "partial", evidence.summary.reason_codes
    assert "schema1_loop_coverage_missing" in evidence.summary.reason_codes
    assert evidence.summary.observed_attempt_count == 1
    assert evidence.summary.accepted_attempt_count == 1
    assert evidence.summary.accepted_event_count == 4
    assert evidence.summary.latest_event_id == 4
    assert len(evidence.attempts) == 1
    assert evidence.attempts[0].state == "observed_returned"
    assert [event.kind for event in evidence.events] == [
        "attempt_started",
        "task_started",
        "task_completed",
        "attempt_returned",
    ]
    assert all(event.branch_class is None and event.loop_mode is None for event in evidence.events)
    assert database.read_bytes() == before
    assert not tuple(database.parent.glob(f"{database.name}-*"))


def test_missing_journal_is_partial_without_creating_a_file(tmp_path: Path) -> None:
    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"

    evidence = read_d6_node_observation_journal_v1(snapshot, ())

    assert evidence.summary.coverage == "partial"
    assert evidence.summary.reason_codes == ("journal_missing",)
    assert evidence.attempts == ()
    assert evidence.events == ()
    assert not database.exists()


def test_reader_rejects_unsupported_schema_and_corrupt_file_read_only(tmp_path: Path) -> None:
    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    _write_root_v2_attempt(snapshot)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"
    for version in (0, 99):
        with sqlite3.connect(database) as connection:
            connection.execute(f"PRAGMA user_version={version}")
        before = database.read_bytes()

        unsupported = read_d6_node_observation_journal_v1(snapshot, ())

        assert unsupported.summary.coverage == "unavailable"
        assert unsupported.summary.reason_codes == ("unsupported_schema",)
        assert unsupported.summary.schema_version == version
        assert database.read_bytes() == before

    database.write_bytes(b"not a sqlite journal")
    before_corrupt = database.read_bytes()
    corrupt = read_d6_node_observation_journal_v1(snapshot, ())
    assert corrupt.summary.coverage == "unavailable"
    assert corrupt.summary.reason_codes == ("journal_corrupt",)
    assert database.read_bytes() == before_corrupt


@pytest.mark.parametrize("tamper", ("vector", "pointer", "ordinal", "enum"))
def test_reader_keeps_valid_attempt_when_another_attempt_is_invalid(
    tmp_path: Path,
    tamper: str,
) -> None:
    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    _write_root_v2_attempt(snapshot)
    _write_root_v2_attempt(snapshot)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"
    with sqlite3.connect(database) as connection:
        trigger_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='events_append_only_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER events_append_only_update")
        invalid_attempt_id = connection.execute(
            "SELECT attempt_id FROM events ORDER BY event_id DESC LIMIT 1"
        ).fetchone()[0]
        if tamper == "vector":
            connection.execute(
                "UPDATE events SET iteration_vector_json='[true]' "
                "WHERE attempt_id=? AND kind='task_started'",
                (invalid_attempt_id,),
            )
        elif tamper == "pointer":
            connection.execute(
                "UPDATE events SET node_pointer='/unknown/node' "
                "WHERE attempt_id=? AND kind='task_started'",
                (invalid_attempt_id,),
            )
        elif tamper == "ordinal":
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute(
                "UPDATE events SET task_ordinal=0 WHERE attempt_id=? AND kind='task_started'",
                (invalid_attempt_id,),
            )
        else:
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute(
                "UPDATE events SET kind='unknown_kind' WHERE attempt_id=? AND kind='task_started'",
                (invalid_attempt_id,),
            )
        connection.execute(trigger_sql)
        connection.commit()

    evidence = read_d6_node_observation_journal_v1(snapshot, ())

    assert evidence.summary.coverage == "partial", evidence.summary.reason_codes
    assert "invalid_attempt" in evidence.summary.reason_codes
    assert evidence.summary.observed_attempt_count == 2
    assert evidence.summary.accepted_attempt_count == 1
    assert evidence.summary.excluded_attempt_count == 1
    assert evidence.summary.accepted_event_count == 4
    assert evidence.summary.excluded_event_count == 4
    assert len(evidence.attempts) == 1


def test_reader_rejects_attempt_sequence_out_of_event_order(tmp_path: Path) -> None:
    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    _write_root_v2_attempt(snapshot, task_count=2)
    _write_root_v2_attempt(snapshot)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"
    with sqlite3.connect(database) as connection:
        trigger_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='events_append_only_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER events_append_only_update")
        invalid_attempt_id = connection.execute(
            "SELECT attempt_id FROM events ORDER BY event_id DESC LIMIT 1"
        ).fetchone()[0]
        connection.execute(
            "UPDATE events SET sequence=99 WHERE attempt_id=? AND sequence=3",
            (invalid_attempt_id,),
        )
        connection.execute(
            "UPDATE events SET sequence=3 WHERE attempt_id=? AND sequence=4",
            (invalid_attempt_id,),
        )
        connection.execute(
            "UPDATE events SET sequence=4 WHERE attempt_id=? AND sequence=99",
            (invalid_attempt_id,),
        )
        connection.execute(trigger_sql)
        connection.commit()

    evidence = read_d6_node_observation_journal_v1(snapshot, ())

    assert evidence.summary.accepted_attempt_count == 1
    assert evidence.summary.excluded_attempt_count == 1
    assert "invalid_attempt" in evidence.summary.reason_codes


def test_reader_excludes_unverified_scope_race_without_losing_known_attempt(
    tmp_path: Path,
) -> None:
    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    _write_root_v2_attempt(snapshot)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"
    unknown_attempt_id = str(uuid4())
    timestamp = datetime.now(UTC).isoformat(timespec="microseconds")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                unknown_attempt_id,
                "unobserved-child-execution",
                "unobserved-child-workflow",
                "unobserved-child-definition",
                1,
                "a" * 64,
                "b" * 64,
                timestamp,
            ),
        )
        connection.execute(
            "INSERT INTO events(attempt_id, sequence, kind, observed_at) "
            "VALUES (?, 1, 'attempt_started', ?)",
            (unknown_attempt_id, timestamp),
        )
        connection.execute("UPDATE journal_meta SET event_count=event_count+1")
        connection.commit()

    evidence = read_d6_node_observation_journal_v1(snapshot, ())

    assert evidence.summary.coverage == "partial"
    assert "unverified_scope" in evidence.summary.reason_codes
    assert evidence.summary.observed_attempt_count == 2
    assert evidence.summary.accepted_attempt_count == 1
    assert evidence.summary.excluded_attempt_count == 1
    assert evidence.summary.accepted_event_count == 4
    assert evidence.summary.excluded_event_count == 1
    assert getattr(evidence.summary, "retry_from_event_id", None) == 5
    assert all(
        item.identity.execution_id != "unobserved-child-execution" for item in evidence.attempts
    )


def test_reader_reports_root_binding_mismatch_without_discarding_file(
    tmp_path: Path,
) -> None:
    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    _write_root_v2_attempt(snapshot)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"
    with sqlite3.connect(database) as connection:
        trigger_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='journal_binding_immutable_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER journal_binding_immutable_update")
        connection.execute("UPDATE root_binding SET root_run_id='other-run'")
        connection.execute(trigger_sql)
        connection.commit()
    before = database.read_bytes()

    evidence = read_d6_node_observation_journal_v1(snapshot, ())

    assert evidence.summary.coverage == "unavailable"
    assert evidence.summary.reason_codes == ("root_binding_mismatch",)
    assert evidence.summary.schema_version == 2
    assert database.read_bytes() == before


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    (
        ("oversized", "journal_oversized"),
        ("unsafe", "journal_unsafe"),
        ("busy", "journal_busy"),
    ),
)
def test_reader_reports_bounded_file_failures_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected_reason: str,
) -> None:
    from codex_bridge.workflows import d6_node_observation_reader

    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    _write_root_v2_attempt(snapshot)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"
    before = database.read_bytes()
    if failure == "oversized":
        monkeypatch.setattr(d6_node_observation_reader, "MAX_JOURNAL_BYTES", 1)
    elif failure == "unsafe":
        database.with_name(database.name + "-shm").mkdir()
    else:

        def busy_connection(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(d6_node_observation_reader.sqlite3, "connect", busy_connection)

    evidence = read_d6_node_observation_journal_v1(snapshot, ())

    assert evidence.summary.coverage == "unavailable"
    assert evidence.summary.reason_codes == (expected_reason,)
    assert database.read_bytes() == before


def test_reader_excludes_orphan_event_and_keeps_verified_attempt(
    tmp_path: Path,
) -> None:
    _root, snapshot, _ledger = _unstarted_fixture(tmp_path)
    _write_root_v2_attempt(snapshot)
    database = snapshot.directory.parent / "d6-node-observations.sqlite"
    timestamp = datetime.now(UTC).isoformat(timespec="microseconds")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO events(attempt_id, sequence, kind, observed_at) "
            "VALUES ('orphan-attempt', 1, 'attempt_started', ?)",
            (timestamp,),
        )
        connection.execute("UPDATE journal_meta SET event_count=event_count+1")
        connection.commit()

    evidence = read_d6_node_observation_journal_v1(snapshot, ())

    assert evidence.summary.coverage == "partial"
    assert "orphan_event" in evidence.summary.reason_codes
    assert evidence.summary.accepted_attempt_count == 1
    assert evidence.summary.accepted_event_count == 4
    assert evidence.summary.excluded_event_count == 1
    assert len(evidence.attempts) == 1


def test_tree_starting_evidence_marks_journal_missing_and_default_does_not_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_bridge.workflows import d6_node_observation_reader

    _root, snapshot, ledger = _unstarted_fixture(tmp_path)

    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("default tree projection read the observation journal")

    monkeypatch.setattr(
        d6_node_observation_reader,
        "read_d6_node_observation_journal_v1",
        unexpected_read,
    )
    database = snapshot.directory.parent / "dbos.sqlite"
    default = project_d6_tree_status(
        snapshot,
        ledger,
        database,
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
    )
    with_evidence = project_d6_tree_status(
        snapshot,
        ledger,
        database,
        D6RootWorkerObservationV1(ownership_verified=True, alive=True),
        include_execution_evidence=True,
    )

    assert default.status == with_evidence.status == "starting"
    assert default._execution_evidence is None
    assert with_evidence._execution_evidence is not None
    assert with_evidence._execution_evidence.node_observations is not None
    assert with_evidence._execution_evidence.node_observations.summary.reason_codes == (
        "journal_missing",
    )
    assert not (snapshot.directory.parent / "d6-node-observations.sqlite").exists()
