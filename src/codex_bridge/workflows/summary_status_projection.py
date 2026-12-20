from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..observability import (
    record_workflow_ui_server_stage,
    run_workflow_ui_server_worker_stage,
)

if TYPE_CHECKING:
    from .service import WorkflowListSummary

_ENRICHMENT_BATCH_SIZE = 3
_MAX_ENRICHMENT_QUEUE_SIZE = 50


@dataclass(frozen=True, slots=True)
class _WorkflowSummaryCandidate:
    workflow_id: str
    run_id: str
    updated_at: str
    ledger_identity: str
    evidence_signature: tuple[object, ...] | None


class WorkflowSummaryStatusProjection:
    """Share versioned status in a bounded cache and enrich missing rows sequentially."""

    def __init__(
        self,
        state_root: Path,
        cache: MutableMapping[str, Any],
        inspect: Callable[[str], Awaitable[tuple[Any, dict[str, Any]]]],
        cache_unverified: Callable[[_WorkflowSummaryCandidate, Any | None], Awaitable[None]],
    ) -> None:
        self._state_root = state_root
        self._cache = cache
        self._inspect = inspect
        self._cache_unverified = cache_unverified
        self._queue: deque[_WorkflowSummaryCandidate] = deque()
        self._queued: set[_WorkflowSummaryCandidate] = set()
        self._task: asyncio.Task[None] | None = None
        self._active: _WorkflowSummaryCandidate | None = None

    async def project(
        self,
        *,
        limit: int,
        list_reader: Callable[[Path, int], list[WorkflowListSummary]],
        signature_reader: Callable[
            [Path, Sequence[tuple[str, str]]],
            dict[str, tuple[object, ...] | None],
        ],
        version_builder: Callable[[str, str, str, str, tuple[object, ...]], str],
    ) -> list[WorkflowListSummary]:
        initial = await run_workflow_ui_server_worker_stage(
            "history.ledger_read_initial", list_reader, self._state_root, limit
        )
        signatures = await run_workflow_ui_server_worker_stage(
            "history.evidence_signature",
            signature_reader,
            self._state_root,
            tuple((row.workflow_id, row.run_id) for row in initial),
        )
        current = await run_workflow_ui_server_worker_stage(
            "history.ledger_read_recheck", list_reader, self._state_root, limit
        )
        projection_started_at = time.monotonic()
        initial_by_id = {row.workflow_id: row for row in initial}
        signatures = {
            row.workflow_id: signatures.get(row.workflow_id)
            if _same_summary_generation(initial_by_id.get(row.workflow_id), row)
            else None
            for row in current
        }
        candidates = {
            row.workflow_id: _candidate_from_summary(row, signatures.get(row.workflow_id))
            for row in current
            if row.ledger_identity is not None
        }
        self._discard_stale(candidates)
        now = time.monotonic()
        projected: list[WorkflowListSummary] = []
        for row in current:
            cached = self._cache.get(row.workflow_id)
            signature = signatures.get(row.workflow_id)
            if signature is not None:
                row = replace(
                    row,
                    status_version=version_builder(
                        row.workflow_id,
                        row.run_id,
                        row.updated_at,
                        row.ledger_identity or "",
                        signature,
                    ),
                )
            cache_matches = (
                cached is not None
                and cached.run_id == row.run_id
                and cached.updated_at == row.updated_at
                and cached.ledger_identity == row.ledger_identity
                and cached.evidence_signature == signature
            )
            if cache_matches and cached is not None:
                status_is_verified = signature is not None and cached.snapshot.status not in {
                    "unknown",
                    "needs_reconciliation",
                }
                if status_is_verified:
                    assert signature is not None
                    projected.append(
                        replace(
                            row,
                            status=cached.snapshot.status,
                            status_verified=True,
                            business_status=cached.snapshot.business_status,
                            status_version=version_builder(
                                row.workflow_id,
                                row.run_id,
                                row.updated_at,
                                row.ledger_identity or "",
                                signature,
                            ),
                        )
                    )
                    continue
                if now < cached.summary_retry_after:
                    projected.append(row)
                    continue
            elif cached is not None:
                self._cache.pop(row.workflow_id, None)
            projected.append(row)
            candidate = candidates.get(row.workflow_id)
            if candidate is not None:
                self._enqueue(candidate)
        self._schedule()
        record_workflow_ui_server_stage("history.cache_projection", projection_started_at)
        return projected

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    def _discard_stale(
        self,
        current: MutableMapping[str, _WorkflowSummaryCandidate],
    ) -> None:
        for queued in tuple(self._queue):
            if current.get(queued.workflow_id) == queued:
                continue
            self._queue.remove(queued)
            self._queued.discard(queued)

    def _enqueue(self, candidate: _WorkflowSummaryCandidate) -> None:
        if candidate == self._active or candidate in self._queued:
            return
        for queued in tuple(self._queue):
            if queued.workflow_id == candidate.workflow_id:
                self._queue.remove(queued)
                self._queued.discard(queued)
        active_count = int(self._active is not None)
        max_queued = _MAX_ENRICHMENT_QUEUE_SIZE - active_count
        if len(self._queue) >= max_queued:
            removed = self._queue.popleft()
            self._queued.discard(removed)
        self._queue.append(candidate)
        self._queued.add(candidate)

    def _schedule(self) -> None:
        if not self._queue or (self._task is not None and not self._task.done()):
            return
        self._task = asyncio.create_task(self._enrich_batch())

    async def _enrich_batch(self) -> None:
        task = asyncio.current_task()
        try:
            processed = 0
            while processed < _ENRICHMENT_BATCH_SIZE and self._queue:
                candidate = self._queue.popleft()
                self._queued.discard(candidate)
                self._active = candidate
                try:
                    snapshot, _tasks = await self._inspect(candidate.workflow_id)
                    cached = self._cache.get(candidate.workflow_id)
                    cache_is_current = (
                        cached is not None
                        and _monitoring_cache_matches_candidate(candidate, cached)
                        and cached.expires_at > time.monotonic()
                    )
                    if not cache_is_current and snapshot.status in {
                        "unknown",
                        "needs_reconciliation",
                    }:
                        await self._cache_unverified(candidate, snapshot)
                except Exception:
                    try:
                        await self._cache_unverified(candidate, None)
                    except Exception:
                        pass
                finally:
                    self._active = None
                processed += 1
        finally:
            if self._task is task:
                self._task = None


def _candidate_from_summary(
    summary: WorkflowListSummary,
    evidence_signature: tuple[object, ...] | None,
) -> _WorkflowSummaryCandidate:
    return _WorkflowSummaryCandidate(
        workflow_id=summary.workflow_id,
        run_id=summary.run_id,
        updated_at=summary.updated_at,
        ledger_identity=summary.ledger_identity or "",
        evidence_signature=evidence_signature,
    )


def _monitoring_cache_matches_candidate(
    candidate: _WorkflowSummaryCandidate,
    cached: Any,
) -> bool:
    return bool(
        cached is not None
        and cached.run_id == candidate.run_id
        and cached.updated_at == candidate.updated_at
        and cached.ledger_identity == candidate.ledger_identity
        and cached.evidence_signature == candidate.evidence_signature
    )


def _same_summary_generation(
    first: WorkflowListSummary | None,
    second: WorkflowListSummary,
) -> bool:
    return bool(
        first is not None
        and first.workflow_id == second.workflow_id
        and first.run_id == second.run_id
        and first.updated_at == second.updated_at
        and first.ledger_identity == second.ledger_identity
    )
