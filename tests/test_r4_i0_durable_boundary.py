from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path


def _environment() -> tuple[Path, dict[str, str]]:
    repository_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    paths = [str(repository_root / "src")]
    inherited_path = environment.get("PYTHONPATH")
    if inherited_path:
        paths.append(inherited_path)
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    return repository_root, environment


def _start_worker(
    worker: Path,
    mode: str,
    database: Path,
    *arguments: str,
) -> subprocess.Popen[str]:
    repository_root, environment = _environment()
    return subprocess.Popen(
        [sys.executable, str(worker), mode, str(database), *arguments],
        cwd=repository_root,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run_send(
    worker: Path,
    database: Path,
    destination_id: str,
    boundary: str,
    command_id: str,
) -> subprocess.CompletedProcess[str]:
    repository_root, environment = _environment()
    return subprocess.run(
        [
            sys.executable,
            str(worker),
            "send",
            str(database),
            destination_id,
            boundary,
            command_id,
        ],
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _wait_for_marker(
    process: subprocess.Popen[str],
    marker: Path,
    *,
    timeout_seconds: float = 30,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(
                f"worker exited before {marker.name}: "
                f"returncode={process.returncode}\n{stdout}\n{stderr}"
            )
        if marker.is_file():
            return
        time.sleep(0.05)
    process.terminate()
    stdout, stderr = process.communicate(timeout=10)
    raise AssertionError(
        f"worker did not reach {marker.name}: returncode={process.returncode}\n{stdout}\n{stderr}"
    )


def _finish_worker(
    process: subprocess.Popen[str],
    *,
    timeout_seconds: float = 30,
) -> tuple[int, str, str]:
    stdout, stderr = process.communicate(timeout=timeout_seconds)
    return process.returncode or 0, stdout, stderr


def _read_workflow(
    database: Path,
    workflow_id: str,
) -> tuple[str, str | None] | None:
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT status, parent_workflow_id FROM workflow_status WHERE workflow_uuid = ?",
            (workflow_id,),
        ).fetchone()
    return (row[0], row[1]) if row is not None else None


def _read_effects(database: Path) -> list[tuple[str, str]]:
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT workflow_id, boundary FROM effect_invocations ORDER BY seq"
        ).fetchall()


def _read_notifications(
    database: Path,
    destination_id: str,
    boundary: str,
) -> list[int]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT consumed FROM notifications "
            "WHERE destination_uuid = ? AND topic = ? "
            "ORDER BY created_at_epoch_ms",
            (destination_id, f"r4-i0-boundary:{boundary}"),
        ).fetchall()
    return [row[0] for row in rows]


def _read_recv_count(database: Path, workflow_id: str) -> int:
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM operation_outputs "
            "WHERE workflow_uuid = ? AND function_name = 'DBOS.recv'",
            (workflow_id,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def _create_effect_ledger(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE effect_invocations ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "workflow_id TEXT NOT NULL, "
            "boundary TEXT NOT NULL)"
        )


def test_durable_boundary_survives_stop_replay_and_duplicate_permission(
    tmp_path: Path,
) -> None:
    database = tmp_path / "dbos.sqlite"
    ledger = tmp_path / "effects.sqlite"
    marker_directory = tmp_path / "markers"
    worker = Path(__file__).with_name("r4_i0_durable_boundary_worker.py")
    root_id = "r4-i0-root"
    crash_once = tmp_path / "crash-after-root-0-permission"
    _create_effect_ledger(ledger)
    marker_directory.mkdir()

    first = _start_worker(
        worker,
        "start-root",
        database,
        root_id,
        str(ledger),
        str(marker_directory),
        str(crash_once),
    )
    _wait_for_marker(first, marker_directory / "root-0.waiting.json")
    assert _read_workflow(database, root_id) == ("PENDING", None)
    assert _read_effects(ledger) == []

    first.terminate()
    first.communicate(timeout=10)
    assert _read_workflow(database, root_id) == ("PENDING", None)

    (marker_directory / "root-0.waiting.json").unlink()
    recovered = _start_worker(worker, "recover-root", database, root_id)
    _wait_for_marker(recovered, marker_directory / "root-0.waiting.json")
    assert _read_workflow(database, root_id) == ("PENDING", None)

    permission = _run_send(worker, database, root_id, "root-0", "grant-root-0")
    assert permission.returncode == 0, permission.stdout + permission.stderr
    returncode, stdout, stderr = _finish_worker(recovered)
    assert returncode == 86, stdout + stderr
    assert crash_once.is_file()
    assert _read_workflow(database, root_id) == ("PENDING", None)
    assert _read_effects(ledger) == []
    assert _read_notifications(database, root_id, "root-0") == [1]
    assert _read_recv_count(database, root_id) == 1

    duplicate = _run_send(worker, database, root_id, "root-0", "grant-root-0")
    assert duplicate.returncode == 0, duplicate.stdout + duplicate.stderr
    assert _read_notifications(database, root_id, "root-0") == [1]

    boundary_one_marker = marker_directory / "root-1.waiting.json"
    resumed = _start_worker(worker, "recover-root", database, root_id)
    _wait_for_marker(resumed, boundary_one_marker)
    assert _read_workflow(database, root_id) == ("PENDING", None)
    assert _read_effects(ledger) == [(root_id, "root-0")]
    assert _read_recv_count(database, root_id) == 1
    assert _read_notifications(database, root_id, "root-0") == [1]

    permission = _run_send(worker, database, root_id, "root-1", "grant-root-1")
    assert permission.returncode == 0, permission.stdout + permission.stderr
    returncode, stdout, stderr = _finish_worker(resumed)
    assert returncode == 0, stdout + stderr
    result_line = next(line for line in stdout.splitlines() if line.startswith("R4_I0_RESULT="))
    assert json.loads(result_line.partition("=")[2]) == {
        "workflow_id": root_id,
        "completed": ["root-0", "root-1"],
    }
    assert _read_workflow(database, root_id) == ("SUCCESS", None)
    assert _read_effects(ledger) == [
        (root_id, "root-0"),
        (root_id, "root-1"),
    ]
    assert _read_notifications(database, root_id, "root-0") == [1]
    assert _read_notifications(database, root_id, "root-1") == [1]
    assert _read_recv_count(database, root_id) == 2


def test_child_workflow_boundary_can_be_released_by_child_workflow_id(
    tmp_path: Path,
) -> None:
    database = tmp_path / "dbos.sqlite"
    ledger = tmp_path / "effects.sqlite"
    marker_directory = tmp_path / "markers"
    worker = Path(__file__).with_name("r4_i0_durable_boundary_worker.py")
    root_id = "r4-i0-child-root"
    child_id = "r4-i0-child"
    _create_effect_ledger(ledger)
    marker_directory.mkdir()

    process = _start_worker(
        worker,
        "start-child",
        database,
        root_id,
        child_id,
        str(ledger),
        str(marker_directory),
    )
    _wait_for_marker(process, marker_directory / "child.waiting.json")
    assert _read_workflow(database, root_id) == ("PENDING", None)
    assert _read_workflow(database, child_id) == ("PENDING", root_id)
    assert _read_effects(ledger) == []

    permission = _run_send(worker, database, child_id, "child", "grant-child")
    assert permission.returncode == 0, permission.stdout + permission.stderr
    returncode, stdout, stderr = _finish_worker(process)
    assert returncode == 0, stdout + stderr
    result_line = next(line for line in stdout.splitlines() if line.startswith("R4_I0_RESULT="))
    result = json.loads(result_line.partition("=")[2])
    assert result["root_id"] == root_id
    assert result["child_id"] == child_id
    assert result["child_result"] == {
        "workflow_id": child_id,
        "effect": "child",
    }
    assert result["root_effect"] == "root-after-child"
    assert _read_workflow(database, root_id) == ("SUCCESS", None)
    assert _read_workflow(database, child_id) == ("SUCCESS", root_id)
    assert _read_effects(ledger) == [
        (child_id, "child"),
        (root_id, "root-after-child"),
    ]
    assert _read_notifications(database, child_id, "child") == [1]
    assert _read_recv_count(database, child_id) == 1
