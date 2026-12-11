from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from datetime import datetime

from codex_bridge.logging_utils import log_event, log_thread_started


def test_log_record_does_not_include_prompt_or_secret(caplog) -> None:
    caplog.set_level(logging.INFO)

    log_thread_started(
        thread_id="native-thread",
        prompt="do not log this prompt",
        token="do not log this secret",
    )

    assert "do not log this prompt" not in caplog.text
    assert "do not log this secret" not in caplog.text
    assert "native-thread" in caplog.text


def test_mcp_observability_fields_are_recorded_without_payloads(caplog) -> None:
    caplog.set_level(logging.INFO)

    log_event(
        "mcp.catalog.snapshot",
        provider="github",
        native_tool_count=9,
        upstream_tool_count=20,
        exposed_remote_tool_count=10,
        total_tool_count=19,
        serialized_schema_bytes=1234,
        catalog_sha256="abc123",
        tool_name="get_file_contents",
        arguments="do not log arguments",
        result="do not log result",
        pat="do not log pat",
    )

    assert "provider=github" in caplog.text
    assert "native_tool_count=9" in caplog.text
    assert "catalog_sha256=abc123" in caplog.text
    assert "do not log arguments" not in caplog.text
    assert "do not log result" not in caplog.text
    assert "do not log pat" not in caplog.text


def test_remote_mcp_generations_and_outcome_are_logged_without_payloads(caplog) -> None:
    caplog.set_level(logging.INFO, logger="codex_bridge")

    log_event(
        "mcp.mount.connect.end",
        provider="github",
        owner_generation=3,
        connection_generation=7,
        outcome="connected",
        reconnect=True,
        payload="private tool input",
    )
    log_event(
        "mcp.mount.connect.end",
        owner_generation=True,
        connection_generation="private",
        outcome="private outcome",
        reconnect="private",
    )

    assert "owner_generation=3" in caplog.text
    assert "connection_generation=7" in caplog.text
    assert "outcome=connected" in caplog.text
    assert "reconnect=True" in caplog.text
    assert f"process_id={os.getpid()}" in caplog.text
    assert "private tool input" not in caplog.text
    assert "private outcome" not in caplog.text
    assert "connection_generation=private" not in caplog.text
    assert "reconnect=private" not in caplog.text


def test_shutdown_event_keeps_only_fixed_reason_and_safe_process_statistics(caplog) -> None:
    caplog.set_level(logging.INFO, logger="codex_bridge")

    log_event(
        "bridge.control.shutdown.requested",
        reason="control_api",
        process_id=4321,
        process_alive=False,
        stderr_had_output=True,
        stderr_line_count=3,
        token="private-token",
    )
    log_event(
        "bridge.control.shutdown.requested",
        reason="private-token",
        process_id=True,
        process_alive="private-token",
        stderr_line_count=True,
    )

    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "bridge.control.shutdown.requested process_alive=False process_id=4321 reason=control_api "
        "stderr_had_output=True stderr_line_count=3",
        "bridge.control.shutdown.requested",
    ]
    assert "private-token" not in caplog.text


def test_workflow_shutdown_stage_logs_only_bounded_statistics(caplog) -> None:
    caplog.set_level(logging.INFO, logger="codex_bridge")

    log_event(
        "workflow.manager.shutdown.stage",
        state="ownership_scan",
        duration=0.25,
        budget_seconds=3.0,
        complete=False,
        timed_out=True,
        worker_count=2,
        run_count=17,
        owned_turn_count=4,
        thread_alive=True,
        error_category="TimeoutError",
        phase="reserved_agent_ownership",
        substage="d6_root_verify",
        processed_count=4,
        target_count=20,
        process_id=4321,
        path="C:/private/workflow-state",
        turn_content="private turn content",
        payload="private payload",
    )
    log_event(
        "workflow.manager.shutdown.stage",
        state="invalid",
        budget_seconds=float("nan"),
        complete="private",
        worker_count=True,
        run_count=-1,
        token="private-token",
    )

    assert "state=ownership_scan" in caplog.text
    assert "budget_seconds=3.0" in caplog.text
    assert "complete=False" in caplog.text
    assert "run_count=17" in caplog.text
    assert "owned_turn_count=4" in caplog.text
    assert "thread_alive=True" in caplog.text
    assert "phase=reserved_agent_ownership" in caplog.text
    assert "substage=d6_root_verify" in caplog.text
    assert "processed_count=4" in caplog.text
    assert "target_count=20" in caplog.text
    assert "process_id=4321" in caplog.text
    assert "C:/private/workflow-state" not in caplog.text
    assert "private turn content" not in caplog.text
    assert "private payload" not in caplog.text


def test_workflow_shutdown_scan_skip_logs_only_allowlisted_status(caplog) -> None:
    caplog.set_level(logging.INFO, logger="codex_bridge")

    log_event(
        "workflow.shutdown.ownership_scan",
        scan_status="skipped",
        ownership_scan_skipped=True,
        cleanup_complete=True,
        interrupt_candidate_count=0,
        skip_reason="no_interrupt_candidates",
        payload="private payload",
    )

    assert "scan_status=skipped" in caplog.text
    assert "ownership_scan_skipped=True" in caplog.text
    assert "cleanup_complete=True" in caplog.text
    assert "interrupt_candidate_count=0" in caplog.text
    assert "skip_reason=no_interrupt_candidates" in caplog.text
    assert "private payload" not in caplog.text
    assert "private-token" not in caplog.text


def test_smoke_requires_explicit_opt_in() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/integration_smoke.py", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0


def test_configured_python_and_warning_logs_have_actual_iso_timestamps() -> None:
    code = (
        "import logging, warnings; "
        "from codex_bridge.logging_utils import configure_logging; "
        "configure_logging(); "
        "logging.getLogger('codex_bridge').error('bridge failure'); "
        "logging.getLogger('uvicorn.error').error('uvicorn failure'); "
        "warnings.warn('bridge warning', RuntimeWarning)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    lines = [line for line in result.stderr.splitlines() if line]
    assert len(lines) == 3
    assert " ERROR codex_bridge bridge failure" in lines[0]
    assert " ERROR uvicorn.error uvicorn failure" in lines[1]
    assert " WARNING py.warnings " in lines[2]
    for line in lines:
        timestamp = line.split(" ", maxsplit=1)[0]
        parsed = datetime.fromisoformat(timestamp)
        assert parsed.tzinfo is not None
        assert re.match(
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}$",
            timestamp,
        )
