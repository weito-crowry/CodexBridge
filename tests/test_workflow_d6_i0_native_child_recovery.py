from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import uuid4


def _run_worker(
    worker: Path,
    mode: str,
    database: Path,
    root_id: str,
    child_ids: tuple[str, str],
    marker: Path,
    *,
    crash_after_children: bool,
) -> subprocess.CompletedProcess[str]:
    repository_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    paths = [str(repository_root / "src")]
    inherited_path = environment.get("PYTHONPATH")
    if inherited_path:
        paths.append(inherited_path)
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    if crash_after_children:
        environment["D6_I0_CRASH_AFTER_CHILD_RESULTS"] = "1"
    else:
        environment.pop("D6_I0_CRASH_AFTER_CHILD_RESULTS", None)
    return subprocess.run(
        [
            sys.executable,
            str(worker),
            mode,
            str(database),
            root_id,
            child_ids[0],
            child_ids[1],
            str(marker),
        ],
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )


def _read_workflow_rows(
    database: Path,
) -> list[tuple[str, str, str | None]]:
    with sqlite3.connect(database) as connection:
        return connection.execute(
            "SELECT workflow_uuid, status, parent_workflow_id "
            "FROM workflow_status ORDER BY workflow_uuid"
        ).fetchall()


def _read_parent_operations(
    database: Path,
    root_id: str,
) -> list[tuple[str, str | None, bool]]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT function_name, child_workflow_id, output FROM operation_outputs "
            "WHERE workflow_uuid = ? AND child_workflow_id IS NOT NULL "
            "ORDER BY function_id",
            (root_id,),
        ).fetchall()
    return [(row[0], row[1], row[2] is not None) for row in rows]


def test_native_child_results_replay_after_parent_process_crash(tmp_path: Path) -> None:
    database = tmp_path / "dbos.sqlite"
    marker = tmp_path / "after-child-results.json"
    worker = Path(__file__).with_name("d6_i0_native_child_recovery_worker.py")
    root_id, child_a, child_b = (str(uuid4()) for _ in range(3))
    child_ids = (child_a, child_b)

    first = _run_worker(
        worker,
        "start-crash",
        database,
        root_id,
        child_ids,
        marker,
        crash_after_children=True,
    )
    assert first.returncode == 86, first.stdout + first.stderr
    assert json.loads(marker.read_text(encoding="utf-8")) == {
        "root_id": root_id,
        "child_ids": list(child_ids),
        "results": [
            {"call_name": "first", "value": {"value": 11}, "workflow_id": child_a},
            {"call_name": "second", "value": {"value": 23}, "workflow_id": child_b},
        ],
    }

    before = _read_workflow_rows(database)
    assert len(before) == 3
    before_by_id = {row[0]: row for row in before}
    assert before_by_id[root_id][1] == "PENDING"
    assert before_by_id[child_a][1] == "SUCCESS"
    assert before_by_id[child_b][1] == "SUCCESS"
    assert before_by_id[child_a][2] == root_id
    assert before_by_id[child_b][2] == root_id
    assert _read_parent_operations(database, root_id) == [
        ("_child_workflow", child_a, False),
        ("DBOS.getResult", child_a, True),
        ("_child_workflow", child_b, False),
        ("DBOS.getResult", child_b, True),
    ]

    recovered = _run_worker(
        worker,
        "recover",
        database,
        root_id,
        child_ids,
        marker,
        crash_after_children=False,
    )
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result_line = next(
        line for line in recovered.stdout.splitlines() if line.startswith("D6_I0_CHILD_RESULT=")
    )
    result = json.loads(result_line.partition("=")[2])
    assert result == json.loads(marker.read_text(encoding="utf-8"))

    after = _read_workflow_rows(database)
    assert len(after) == 3
    assert all(row[1] == "SUCCESS" for row in after)
    assert _read_parent_operations(database, root_id) == [
        ("_child_workflow", child_a, False),
        ("DBOS.getResult", child_a, True),
        ("_child_workflow", child_b, False),
        ("DBOS.getResult", child_b, True),
    ]
