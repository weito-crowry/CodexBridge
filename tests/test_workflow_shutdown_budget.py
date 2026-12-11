from __future__ import annotations

import pytest

from codex_bridge.shutdown_budget import (
    bridge_runtime_shutdown_budget,
    console_stop_confirmation_budget,
    workflow_manager_shutdown_budget,
)


def test_default_workflow_shutdown_budget_matches_manager_wait_stages() -> None:
    budget = workflow_manager_shutdown_budget(3.0)

    assert budget.graceful_worker_wait_seconds == 2.0
    assert budget.terminate_wait_seconds == 1.0
    assert budget.kill_wait_seconds == 1.0
    assert budget.lifecycle_sync_wait_seconds == 1.0
    assert budget.lifecycle_write_wait_seconds == 10.5
    assert budget.ownership_scan_wait_seconds == 35.0
    assert budget.margin_seconds == 2.0
    assert budget.pre_scan_seconds == 15.5
    assert budget.total_seconds == 52.5
    assert bridge_runtime_shutdown_budget(3.0) == 76.5
    assert console_stop_confirmation_budget(3.0) == 104.5


def test_nondefault_grace_and_worker_wait_share_one_budget() -> None:
    budget = workflow_manager_shutdown_budget(
        7.0,
        graceful_worker_wait_seconds=0.5,
    )

    assert budget.terminate_wait_seconds == 1.0
    assert budget.ownership_scan_wait_seconds == 35.0
    assert budget.total_seconds == 51.0
    assert bridge_runtime_shutdown_budget(7.0, manager_budget_seconds=budget.total_seconds) == 107.0
    assert (
        console_stop_confirmation_budget(7.0, manager_budget_seconds=budget.total_seconds) == 159.0
    )


def test_shutdown_scan_budget_has_a_finite_minimum_and_rejects_invalid_values() -> None:
    budget = workflow_manager_shutdown_budget(0.01, graceful_worker_wait_seconds=0.05)

    assert budget.ownership_scan_wait_seconds == 35.0
    assert budget.total_seconds == 50.55
    with pytest.raises(ValueError):
        workflow_manager_shutdown_budget(0.0)
    with pytest.raises(ValueError):
        workflow_manager_shutdown_budget(3.0, graceful_worker_wait_seconds=0.01)
