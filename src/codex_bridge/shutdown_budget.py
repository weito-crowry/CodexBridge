from __future__ import annotations

import math
from dataclasses import dataclass

DEFAULT_GRACEFUL_WORKER_SHUTDOWN_SECONDS = 2.0
WORKER_TERMINATE_WAIT_SECONDS = 1.0
WORKER_KILL_WAIT_SECONDS = 1.0
LIFECYCLE_SYNC_DRAIN_SECONDS = 1.0
LIFECYCLE_WRITE_DRAIN_SECONDS = 10.5
# A 20-row operational history reached 8 rows in 11.65 seconds after a 3.4-second
# prelude. Linear completion is about 32.5 seconds; keep a small measured margin.
SHUTDOWN_SCAN_MINIMUM_SECONDS = 35.0
SHUTDOWN_MARGIN_SECONDS = 2.0
CONSOLE_STOP_MARGIN_SECONDS = 10.0
CONSOLE_OUTER_GRACE_SLOTS = 15
BRIDGE_RUNTIME_STAGE_SLOTS = 9


@dataclass(frozen=True, slots=True)
class WorkflowManagerShutdownBudget:
    graceful_worker_wait_seconds: float
    terminate_wait_seconds: float
    kill_wait_seconds: float
    lifecycle_sync_wait_seconds: float
    lifecycle_write_wait_seconds: float
    ownership_scan_wait_seconds: float
    margin_seconds: float

    @property
    def pre_scan_seconds(self) -> float:
        return (
            self.graceful_worker_wait_seconds
            + self.terminate_wait_seconds
            + self.kill_wait_seconds
            + self.lifecycle_sync_wait_seconds
            + self.lifecycle_write_wait_seconds
        )

    @property
    def total_seconds(self) -> float:
        return self.pre_scan_seconds + self.ownership_scan_wait_seconds + self.margin_seconds


def workflow_manager_shutdown_budget(
    shutdown_grace_seconds: float,
    *,
    graceful_worker_wait_seconds: float = DEFAULT_GRACEFUL_WORKER_SHUTDOWN_SECONDS,
) -> WorkflowManagerShutdownBudget:
    grace = _positive_finite(shutdown_grace_seconds, "shutdown grace")
    graceful = _positive_finite(graceful_worker_wait_seconds, "worker shutdown wait")
    if not 0.05 <= graceful <= 30.0:
        raise ValueError("workflow worker shutdown wait must be from 0.05 to 30 seconds")
    return WorkflowManagerShutdownBudget(
        graceful_worker_wait_seconds=graceful,
        terminate_wait_seconds=WORKER_TERMINATE_WAIT_SECONDS,
        kill_wait_seconds=WORKER_KILL_WAIT_SECONDS,
        lifecycle_sync_wait_seconds=LIFECYCLE_SYNC_DRAIN_SECONDS,
        lifecycle_write_wait_seconds=LIFECYCLE_WRITE_DRAIN_SECONDS,
        ownership_scan_wait_seconds=max(SHUTDOWN_SCAN_MINIMUM_SECONDS, grace),
        margin_seconds=SHUTDOWN_MARGIN_SECONDS,
    )


def bridge_runtime_shutdown_budget(
    shutdown_grace_seconds: float,
    *,
    stage_count: int = BRIDGE_RUNTIME_STAGE_SLOTS,
    manager_budget_seconds: float | None = None,
) -> float:
    grace = _positive_finite(shutdown_grace_seconds, "shutdown grace")
    if isinstance(stage_count, bool) or not isinstance(stage_count, int) or stage_count < 1:
        raise ValueError("cleanup stage count must be a positive integer")
    manager_budget = (
        workflow_manager_shutdown_budget(grace).total_seconds
        if manager_budget_seconds is None
        else _positive_finite(manager_budget_seconds, "manager shutdown budget")
    )
    # The old 9 × grace budget included one grace-sized Workflow Manager slot.
    return grace * (stage_count - 1) + manager_budget


def console_stop_confirmation_budget(
    shutdown_grace_seconds: float,
    *,
    manager_budget_seconds: float | None = None,
) -> float:
    grace = _positive_finite(shutdown_grace_seconds, "shutdown grace")
    manager_budget = (
        workflow_manager_shutdown_budget(grace).total_seconds
        if manager_budget_seconds is None
        else _positive_finite(manager_budget_seconds, "manager shutdown budget")
    )
    # Keep the other 14 cleanup/grace slots and the existing process-exit margin.
    return grace * (CONSOLE_OUTER_GRACE_SLOTS - 1) + manager_budget + CONSOLE_STOP_MARGIN_SECONDS


def _positive_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return result
