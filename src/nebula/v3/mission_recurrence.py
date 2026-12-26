"""Saving the next occurrence of a recurring Mission, native or harness.

A completed occurrence schedules its successor. The completed run keeps a mark
until that successor is saved, and the error if it could not be, so a failure
is visible on the run and the next Core start tries again. A run that failed
ends its series: nothing follows it, and the run says so.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from .domain import AgentRun, RunStatus, utc_now
from .storage import REVISE_ATTEMPTS, ConflictError, NebulaStore, NotFoundError

# Metadata of a recurring run whose next occurrence is not saved yet. Startup
# finishes that step for a run whose Core stopped between the two.
RECURRENCE_PENDING = "recurrence_pending"
RECURRENCE_ERROR = "recurrence_error"


def recurrence_stalled(run: AgentRun) -> bool:
    """Whether this completed occurrence still owes its series the next one."""

    return run.status == RunStatus.COMPLETE and bool(
        run.metadata.get(RECURRENCE_ERROR) or run.metadata.get(RECURRENCE_PENDING)
    )


def next_occurrence_time(prior: AgentRun, interval: int) -> datetime:
    """When the run after ``prior`` is due.

    Counted from the time ``prior`` was scheduled for, not from its end, so a
    daily Mission keeps its time of day. Times that passed meanwhile are
    skipped.
    """

    now = utc_now()
    step = timedelta(seconds=interval)
    saved = prior.metadata.get("scheduled_for")
    try:
        due = datetime.fromisoformat(saved) if isinstance(saved, str) else now
    except ValueError:  # diagnostic-expected: an unreadable time counts from now
        due = now
    if due.tzinfo is None:
        due = now
    return due + step * max(1, (now - due) // step + 1)


async def next_occurrence_id(
    store: NebulaStore, prior: AgentRun
) -> tuple[str, AgentRun | None]:
    """The id of the run that follows ``prior``, and that run if it exists.

    The id derives from ``prior``, so storage refuses a second successor
    however many workers or restarts schedule it. An occurrence refused
    before it ever started leaves its place to the next id.
    """

    attempt = 0
    while True:
        run_id = str(
            uuid5(NAMESPACE_URL, f"nebula:mission-recurrence:{prior.id}:{attempt}")
        )
        try:
            existing = await store.get(AgentRun, run_id)
        except NotFoundError:  # diagnostic-expected: this occurrence is not saved yet
            return run_id, None
        if existing.status != RunStatus.FAILED or existing.started_at is not None:
            return run_id, existing
        attempt += 1


async def active_series_runs(
    store: NebulaStore, series_id: str, *, exclude_run_id: str
) -> list[AgentRun]:
    # Only readable runs: one unreadable row must not stop a series.
    return [
        item
        async for item in store.iter_readable_entities(AgentRun)
        if str(item.metadata.get("series_id") or "") == series_id
        and item.id != exclude_run_id
        and item.status
        in {
            RunStatus.QUEUED,
            RunStatus.PLANNING,
            RunStatus.RUNNING,
            RunStatus.WAITING_APPROVAL,
        }
    ]


async def record_recurrence_failure(
    store: NebulaStore, run_id: str, error: str
) -> None:
    latest = await store.get(AgentRun, run_id)
    if latest.metadata.get(RECURRENCE_ERROR) == error:
        return
    await store.update_with_event(
        AgentRun,
        latest.id,
        {"metadata": {**latest.metadata, RECURRENCE_ERROR: error}},
        expected_revision=latest.revision,
        run_id=latest.id,
        event_type="run.recurrence_failed",
        event_payload={
            "summary": f"The next occurrence was not scheduled: {error}",
            "error": error,
        },
        actor_id="system",
        idempotency_key=f"run:recurrence_failed:{latest.revision}",
    )


async def record_series_end(store: NebulaStore, run_id: str) -> None:
    """Say on a recurring run that failed or broke off that nothing follows it.

    Only a run still marked as owing its series an occurrence is changed, so
    repeating this is safe and a series from an older Core stays as it was.
    """

    run = await store.get(AgentRun, run_id)
    if (
        run.status not in {RunStatus.FAILED, RunStatus.INTERRUPTED}
        or not isinstance(run.metadata.get("repeat_interval_seconds"), int)
        or not run.metadata.get(RECURRENCE_PENDING)
    ):
        return
    prior_id = run.metadata.get("recurrence_of_run_id")
    if run.started_at is None and isinstance(prior_id, str):
        try:
            prior = await store.get(AgentRun, prior_id)
        except NotFoundError:  # diagnostic-expected: the earlier run was deleted
            pass
        else:
            # An occurrence that could not be saved whole leaves its place to
            # another, which the run before it still owes or already has.
            if (
                recurrence_stalled(prior)
                or (await next_occurrence_id(store, prior))[1] is not None
            ):
                return

    def plan(latest: AgentRun) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if latest.status not in {RunStatus.FAILED, RunStatus.INTERRUPTED}:
            return None
        ended = "failed" if latest.status == RunStatus.FAILED else "was interrupted"
        cause = next(
            (
                text
                for key in ("error", "final_summary", "recovery_detail")
                if isinstance(text := latest.metadata.get(key), str) and text.strip()
            ),
            None,
        )
        error = f"this run {ended}" + (f": {cause[:500]}" if cause else "")
        metadata = {
            key: value
            for key, value in latest.metadata.items()
            if key != RECURRENCE_PENDING
        }
        return (
            {"metadata": {**metadata, RECURRENCE_ERROR: error}},
            {
                "summary": f"The next occurrence was not scheduled: {error}",
                "error": error,
            },
        )

    await store.revise_run_with_event(
        run_id,
        plan,
        event_type="run.recurrence_failed",
        idempotency_key="run:series_ended",
    )


async def clear_recurrence_failure(
    store: NebulaStore, run_id: str, successor_run_id: str
) -> None:
    for attempt in range(1, REVISE_ATTEMPTS + 1):
        latest = await store.get(AgentRun, run_id)
        settled = {RECURRENCE_ERROR, RECURRENCE_PENDING}
        if not settled & latest.metadata.keys():
            return
        try:
            await store.update_with_event(
                AgentRun,
                latest.id,
                {
                    "metadata": {
                        key: value
                        for key, value in latest.metadata.items()
                        if key not in settled
                    }
                },
                expected_revision=latest.revision,
                run_id=latest.id,
                event_type="run.recurrence_scheduled",
                event_payload={"successor_run_id": successor_run_id},
                actor_id="system",
                idempotency_key=f"run:recurrence_scheduled:{successor_run_id}",
            )
            return
        except ConflictError:  # diagnostic-expected: clear the mark on the newest run
            if attempt == REVISE_ATTEMPTS:
                raise
