"""Durable project observations of vendor-reported harness quota windows."""

from __future__ import annotations

from .async_utils import async_done_callback

import asyncio
import hashlib
from collections import defaultdict
from contextlib import suppress
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from .butler_oversight import (
    ButlerEventPayload,
    ButlerEvidenceRef,
    _append_project_event,
    _entity_in_transaction,
    incident_id,
    project_stream_id,
    resolve_unused_incident,
)
from .diagnostics import create_diagnostic_task
from .domain import (
    ButlerGoalWatch,
    ButlerHarnessQuota,
    ButlerIncident,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    HarnessKind,
    HarnessProfile,
    HarnessSession,
    HarnessTurn,
    utc_now,
)
from .harness_quota import HarnessQuotaSnapshot
from .runtime_usage import HarnessQuotaRead, RuntimeUsageService
from .storage import NebulaStore, NotFoundError

if TYPE_CHECKING:
    from .storage import StoreTransaction


LOW_QUOTA_PERCENT = 20.0
AUTO_CHECK_INTERVAL = timedelta(minutes=1)
# Vendors round one window's reset time differently: Claude's turn notices give
# whole seconds, its usage answer microseconds, and either may land a second
# off. Real windows last hours, so resets this close are the same window.
SAME_RESET_TOLERANCE = timedelta(minutes=1)
# Harnesses whose account windows Core can read on demand.
ACCOUNT_READ_KINDS = frozenset(
    {HarnessKind.CODEX_APP_SERVER, HarnessKind.CLAUDE_AGENT_SDK, HarnessKind.GROK_ACP}
)
_ACTIVE_GOALS = {
    ChatGoalStatus.RUNNING,
    ChatGoalStatus.PAUSED,
    ChatGoalStatus.BLOCKED,
}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def quota_state_id(engagement_id: str, profile_id: str, window_id: str) -> str:
    return f"butler-quota:{_hash(':'.join((engagement_id, profile_id, window_id)))}"


def _window_instance(snapshot: HarnessQuotaSnapshot) -> str:
    return _hash(
        snapshot.resets_at.isoformat() if snapshot.resets_at else "unknown-reset"
    )


def _same_window(
    previous: ButlerHarnessQuota | None, snapshot: HarnessQuotaSnapshot
) -> bool:
    """Whether a reading describes the window already saved, not a new one."""

    if previous is None:
        return False
    if previous.resets_at is None:
        return True
    if snapshot.resets_at is None:
        # A notice without a reset time cannot announce a new window while the
        # saved one still runs.
        return snapshot.observed_at < previous.resets_at
    return abs(snapshot.resets_at - previous.resets_at) <= SAME_RESET_TOLERANCE


def _incident_key(profile_id: str, window_id: str, window_instance: str) -> str:
    return (
        f"harness-low-quota:{_hash(':'.join((profile_id, window_id, window_instance)))}"
    )


def _rate_limit_incident_key(profile_id: str) -> str:
    return f"harness-rate-limited:{_hash(profile_id)}"


async def _candidate_watches(
    store: NebulaStore, profile_id: str
) -> dict[str, list[str]]:
    with store.database.read_only():
        watches = [
            watch
            async for watch in store.iter_readable_entities(
                ButlerGoalWatch, {"closed_at": None}
            )
            if watch.status in _ACTIVE_GOALS
        ]
        sessions = await store.get_many(
            ChatSession, (watch.session_id for watch in watches)
        )
    projects: dict[str, list[str]] = defaultdict(list)
    for watch in watches:
        session = sessions.get(watch.session_id)
        if (
            session is not None
            and session.engagement_id == watch.engagement_id
            and session.harness_profile_id == profile_id
        ):
            projects[watch.engagement_id].append(watch.id)
    return projects


async def _current_binding(
    store: NebulaStore,
    transaction: StoreTransaction,
    *,
    engagement_id: str,
    watch_ids: list[str],
    profile_id: str,
    harness_kind: HarnessKind,
) -> tuple[list[str], list[str]]:
    profile = await _entity_in_transaction(transaction, HarnessProfile, profile_id)
    if profile is None or not profile.enabled or profile.kind != harness_kind:
        return [], []
    # The store reuses the open transaction for each batched read.
    by_id = await store.get_many(ButlerGoalWatch, watch_ids)
    watches = [
        watch
        for watch_id in watch_ids
        if (watch := by_id.get(watch_id)) is not None
        and watch.engagement_id == engagement_id
        and watch.closed_at is None
        and watch.status in _ACTIVE_GOALS
    ]
    goals = await store.get_many(ChatGoal, (watch.goal_id for watch in watches))
    sessions = await store.get_many(
        ChatSession, (watch.session_id for watch in watches)
    )
    goal_ids: list[str] = []
    session_ids: list[str] = []
    for watch in watches:
        goal = goals.get(watch.goal_id)
        session = sessions.get(watch.session_id)
        if (
            goal is None
            or goal.engagement_id != engagement_id
            or goal.status not in _ACTIVE_GOALS
            or session is None
            or session.engagement_id != engagement_id
            or session.harness_profile_id != profile_id
        ):
            continue
        goal_ids.append(goal.id)
        session_ids.append(session.id)
    return list(dict.fromkeys(goal_ids))[-100:], list(dict.fromkeys(session_ids))[-100:]


def _already_observed(
    previous: ButlerHarnessQuota | None,
    snapshot: HarnessQuotaSnapshot,
    observation_key: str,
) -> bool:
    # Vendor notices can arrive after a newer window was saved.
    return previous is not None and (
        previous.observed_at > snapshot.observed_at
        or previous.observation_key == observation_key
    )


async def _transition_incident(
    transaction: StoreTransaction,
    *,
    engagement_id: str,
    key: str,
    snapshot: HarnessQuotaSnapshot,
    state_ref: ButlerEvidenceRef,
    goal_ids: list[str],
    session_ids: list[str],
    low: bool,
    window_reset: bool = False,
) -> None:
    """Open, update or resolve one window's incident; unchanged facts add nothing."""

    record_id = incident_id(engagement_id, key)
    previous = await _entity_in_transaction(transaction, ButlerIncident, record_id)
    if low:
        impact = (
            f"{snapshot.window_label}: {snapshot.remaining_percent:.1f}% remaining"
            + (
                f"; resets at {snapshot.resets_at.isoformat()}"
                if snapshot.resets_at
                else "."
            )
        )
        if previous is None:
            incident = ButlerIncident(
                id=record_id,
                engagement_id=engagement_id,
                incident_key=key,
                source="harness_quota",
                verification_state="vendor_reported",
                summary="Harness quota is at or below 20% remaining.",
                impact=impact,
                next_action="Review the quota window or select another harness.",
                evidence_refs=[state_ref.model_dump()],
                goal_ids=goal_ids,
                session_ids=session_ids,
                observed_at=snapshot.observed_at,
            )
            (await transaction.add(incident))
            event_type = "incident.opened"
        else:
            reopened = previous.status == "resolved"
            all_goal_ids = list(dict.fromkeys([*previous.goal_ids, *goal_ids]))[-100:]
            all_session_ids = list(
                dict.fromkeys([*previous.session_ids, *session_ids])
            )[-100:]
            if (
                not reopened
                and previous.impact == impact
                and previous.goal_ids == all_goal_ids
                and previous.session_ids == all_session_ids
            ):
                return
            incident = await transaction.update(
                ButlerIncident,
                record_id,
                {
                    "status": "open" if reopened else previous.status,
                    "impact": impact,
                    "evidence_refs": [state_ref.model_dump()],
                    "goal_ids": all_goal_ids,
                    "session_ids": all_session_ids,
                    "observed_at": snapshot.observed_at
                    if reopened
                    else previous.observed_at,
                    "acknowledged_at": None if reopened else previous.acknowledged_at,
                    "resolved_at": None,
                },
                expected_revision=previous.revision,
            )
            event_type = "incident.reopened" if reopened else "incident.updated"
    elif previous is not None and previous.status != "resolved":
        incident = await transaction.update(
            ButlerIncident,
            record_id,
            {"status": "resolved", "resolved_at": snapshot.observed_at},
            expected_revision=previous.revision,
        )
        event_type = "incident.resolved"
    else:
        return
    (
        await _append_project_event(
            transaction,
            engagement_id=engagement_id,
            event_type=event_type,
            payload=ButlerEventPayload(
                project_id=engagement_id,
                source="harness",
                actor_role="core",
                summary=(
                    "Previous harness quota window ended."
                    if window_reset
                    else incident.summary
                    if low
                    else "Harness quota rose above 20%."
                ),
                metrics={
                    "harness_kind": snapshot.harness_kind.value,
                    "remaining_percent": snapshot.remaining_percent,
                },
                verification_state="vendor_reported",
                evidence_refs=[
                    ButlerEvidenceRef(
                        kind="incident", id=incident.id, project_id=engagement_id
                    ),
                    state_ref,
                ],
                incident_key=key,
            ),
            idempotency_key=f"harness-quota-incident:{incident.id}:{snapshot.observed_at.isoformat()}:{event_type}",
            now=utc_now(),
        )
    )


async def record_harness_quota(
    store: NebulaStore, *, profile_id: str, snapshot: HarnessQuotaSnapshot
) -> int:
    """Persist only authoritative numeric windows for affected watched projects."""

    if snapshot.source not in {
        "codex.account/rateLimits/read",
        "claude.RateLimitEvent",
        "claude.get_usage",
        "grok._x.ai/billing",
    }:
        return 0
    observation_key = _hash(
        f"{profile_id}:{snapshot.window_id}:{snapshot.observed_at.isoformat()}:"
        f"{snapshot.used_percent}:{snapshot.remaining_percent}:{snapshot.resets_at}"
    )
    reading = snapshot
    low = snapshot.remaining_percent <= LOW_QUOTA_PERCENT
    watches = await _candidate_watches(store, profile_id)
    state_ids = {
        engagement_id: quota_state_id(engagement_id, profile_id, snapshot.window_id)
        for engagement_id in watches
    }
    with store.database.read_only():
        observed = await store.get_many(ButlerHarnessQuota, state_ids.values())
    saved = 0
    for engagement_id, watch_ids in watches.items():
        state_id = state_ids[engagement_id]
        if _already_observed(observed.get(state_id), snapshot, observation_key):
            continue
        async with store.transaction(immediate=True) as transaction:
            (
                await transaction.lock_operation_stream(
                    project_stream_id(engagement_id), project_id=engagement_id
                )
            )
            previous = await _entity_in_transaction(
                transaction, ButlerHarnessQuota, state_id
            )
            if _already_observed(previous, snapshot, observation_key):
                continue
            goal_ids, session_ids = await _current_binding(
                store,
                transaction,
                engagement_id=engagement_id,
                watch_ids=watch_ids,
                profile_id=profile_id,
                harness_kind=snapshot.harness_kind,
            )
            if not session_ids:
                continue
            snapshot = reading
            if previous is not None and _same_window(previous, reading):
                # Keep the saved identity, whichever way an earlier reading (or
                # an older Core) wrote the reset time, so the window's incident
                # and its acknowledgment carry on.
                instance = previous.window_instance
                if previous.resets_at is not None:
                    snapshot = reading.model_copy(
                        update={"resets_at": previous.resets_at}
                    )
            else:
                instance = _window_instance(reading)
            # An idle rolling window moves its reset with every reading, so a
            # new reset alone is news only once the window has been used.
            changed = (
                previous is None
                or abs(previous.used_percent - snapshot.used_percent) > 1e-6
                or (previous.window_instance != instance and snapshot.used_percent > 0)
            )
            values = {
                "window_label": snapshot.window_label,
                "window_instance": instance,
                "observation_key": observation_key,
                "source": snapshot.source,
                "used_percent": snapshot.used_percent,
                "remaining_percent": snapshot.remaining_percent,
                "observed_at": snapshot.observed_at,
                "resets_at": snapshot.resets_at,
                "threshold_state": "at_or_below" if low else "above",
            }
            if previous is None:
                (
                    await transaction.add(
                        ButlerHarnessQuota(
                            id=state_id,
                            engagement_id=engagement_id,
                            harness_profile_id=profile_id,
                            window_id=snapshot.window_id,
                            window_label=snapshot.window_label,
                            window_instance=instance,
                            observation_key=observation_key,
                            source=snapshot.source,
                            used_percent=snapshot.used_percent,
                            remaining_percent=snapshot.remaining_percent,
                            observed_at=snapshot.observed_at,
                            resets_at=snapshot.resets_at,
                            threshold_state="at_or_below" if low else "above",
                        )
                    )
                )
            else:
                (
                    await transaction.update(
                        ButlerHarnessQuota,
                        state_id,
                        values,
                        expected_revision=previous.revision,
                    )
                )
            state_ref = ButlerEvidenceRef(
                kind="resource", id=state_id, project_id=engagement_id
            )
            if changed:
                (
                    await _append_project_event(
                        transaction,
                        engagement_id=engagement_id,
                        event_type="resource.harness_quota_observed",
                        payload=ButlerEventPayload(
                            project_id=engagement_id,
                            source="harness",
                            actor_role="core",
                            summary="Harness quota window observed.",
                            metrics={
                                "harness_profile_id": profile_id,
                                "quota_source": snapshot.source,
                                "window_id": snapshot.window_id,
                                "used_percent": snapshot.used_percent,
                                "remaining_percent": snapshot.remaining_percent,
                                "observed_at": snapshot.observed_at.isoformat(),
                            },
                            verification_state="vendor_reported",
                            evidence_refs=[state_ref],
                        ),
                        idempotency_key=f"harness-quota:{observation_key}",
                        now=utc_now(),
                    )
                )
            if previous is not None and previous.window_instance != instance:
                (
                    await _transition_incident(
                        transaction,
                        engagement_id=engagement_id,
                        key=_incident_key(
                            profile_id, snapshot.window_id, previous.window_instance
                        ),
                        snapshot=snapshot,
                        state_ref=state_ref,
                        goal_ids=goal_ids,
                        session_ids=session_ids,
                        low=False,
                        window_reset=True,
                    )
                )
            (
                await _transition_incident(
                    transaction,
                    engagement_id=engagement_id,
                    key=_incident_key(profile_id, snapshot.window_id, instance),
                    snapshot=snapshot,
                    state_ref=state_ref,
                    goal_ids=goal_ids,
                    session_ids=session_ids,
                    low=low,
                )
            )
        saved += 1
    return saved


async def _profiles_in_use(store: NebulaStore, engagement_id: str) -> set[str]:
    """Enabled harness profiles that an active watched goal's chat runs on."""

    watches = [
        watch
        for watch in await store.find_entities(
            ButlerGoalWatch, {"closed_at": None}, engagement_id=engagement_id
        )
        if watch.status in _ACTIVE_GOALS
    ]
    goals = await store.get_many(ChatGoal, (watch.goal_id for watch in watches))
    sessions = await store.get_many(
        ChatSession, (watch.session_id for watch in watches)
    )
    used = {
        session.harness_profile_id
        for watch in watches
        if (goal := goals.get(watch.goal_id)) is not None
        and goal.engagement_id == engagement_id
        and goal.status in _ACTIVE_GOALS
        and (session := sessions.get(watch.session_id)) is not None
        and session.engagement_id == engagement_id
        and session.harness_profile_id
    }
    profiles = await store.get_many(HarnessProfile, used)
    return {profile.id for profile in profiles.values() if profile.enabled}


async def _unused_harness_incidents(
    store: NebulaStore, engagement_id: str
) -> list[ButlerIncident]:
    incidents = await store.find_entities(
        ButlerIncident,
        {
            "status": ["open", "acknowledged"],
            "source": ["harness_quota", "harness_rate_limit"],
        },
        engagement_id=engagement_id,
    )
    if not incidents:
        return []
    in_use = await _profiles_in_use(store, engagement_id)
    limited_keys = {_rate_limit_incident_key(profile_id) for profile_id in in_use}
    states = await store.get_many(
        ButlerHarnessQuota,
        (
            ref["id"]
            for incident in incidents
            for ref in incident.evidence_refs
            if ref.get("kind") == "resource"
        ),
    )
    unused = []
    for incident in incidents:
        if incident.source == "harness_rate_limit":
            if incident.incident_key not in limited_keys:
                unused.append(incident)
            continue
        state = next(
            (
                states[ref["id"]]
                for ref in incident.evidence_refs
                if ref.get("id") in states
            ),
            None,
        )
        # Without its saved window the incident's harness is unknown.
        if state is not None and state.harness_profile_id not in in_use:
            unused.append(incident)
    return unused


async def settle_unused_harness_incidents(
    store: NebulaStore, engagement_id: str
) -> int:
    """Resolve harness incidents once no active goal runs on that harness.

    Readings are recorded only for projects using the harness, so after the
    goal ends or its chat moves elsewhere, as the incident advises, no later
    reading could resolve it.
    """

    with store.database.read_only():
        if not await _unused_harness_incidents(store, engagement_id):
            return 0
    async with store.transaction(immediate=True) as transaction:
        await transaction.lock_operation_stream(
            project_stream_id(engagement_id), project_id=engagement_id
        )
        unused = await _unused_harness_incidents(store, engagement_id)
        for incident in unused:
            await resolve_unused_incident(
                transaction,
                incident,
                source="harness",
                summary="No active goal uses this harness now.",
            )
    return len(unused)


def _rate_limit_transition_needed(
    prior: ButlerIncident | None, observed_at: datetime, *, recovered: bool
) -> bool:
    if prior is None:
        return not recovered
    if recovered:
        return prior.status != "resolved" and observed_at >= prior.observed_at
    return prior.status == "resolved" and (
        prior.resolved_at is None or observed_at > prior.resolved_at
    )


async def record_harness_rate_limit(
    store: NebulaStore,
    *,
    profile_id: str,
    turn_id: str,
    activity_event_id: str,
    observed_at: datetime,
    recovered: bool = False,
) -> bool:
    """Record a vendor rejection separately from unknown numeric quota.

    A later successful usage event from this profile resolves the rejection.
    The saved harness turn, session, and active watches bind the event to one
    project before a project-scoped incident is written.
    """

    with store.database.read_only():
        try:
            turn = await store.get(HarnessTurn, turn_id)
            session = await store.get(HarnessSession, turn.harness_session_id)
            profile = await store.get(HarnessProfile, profile_id)
        except NotFoundError:
            # diagnostic-expected: a stale activity callback has no surviving
            # turn/session/profile to cite, so no incident can be attributed.
            return False
        if (
            turn.engagement_id != session.engagement_id
            or session.harness_profile_id != profile_id
            or not profile.enabled
        ):
            return False
        engagement_id = turn.engagement_id
        key = _rate_limit_incident_key(profile_id)
        record_id = incident_id(engagement_id, key)
        prior = None
        with suppress(NotFoundError):
            prior = await store.get(ButlerIncident, record_id)
        if not _rate_limit_transition_needed(prior, observed_at, recovered=recovered):
            return False

    watch_ids = (await _candidate_watches(store, profile_id)).get(engagement_id, [])
    if not watch_ids:
        return False
    async with store.transaction(immediate=True) as transaction:
        await transaction.lock_operation_stream(
            project_stream_id(engagement_id), project_id=engagement_id
        )
        # An intervening report can settle or reopen the incident while the
        # candidate watches are read. Decide again under the project lock.
        prior = await _entity_in_transaction(transaction, ButlerIncident, record_id)
        if not _rate_limit_transition_needed(prior, observed_at, recovered=recovered):
            return False
        goal_ids, session_ids = await _current_binding(
            store,
            transaction,
            engagement_id=engagement_id,
            watch_ids=watch_ids,
            profile_id=profile_id,
            harness_kind=profile.kind,
        )
        if not session_ids:
            return False
        if recovered:
            assert prior is not None
            incident = await transaction.update(
                ButlerIncident,
                prior.id,
                {"status": "resolved", "resolved_at": observed_at},
                expected_revision=prior.revision,
            )
            event_type = "incident.resolved"
            summary = "Harness usage succeeded after a rate-limit rejection."
        else:
            if prior is None:
                incident = ButlerIncident(
                    id=record_id,
                    engagement_id=engagement_id,
                    incident_key=key,
                    source="harness_rate_limit",
                    verification_state="vendor_reported",
                    summary="Harness rejected a request because of a rate limit.",
                    impact="Harness requests may be delayed; numeric quota remains unknown.",
                    next_action="Wait for the rate limit to clear or select another harness.",
                    evidence_refs=[
                        ButlerEvidenceRef(
                            kind="harness_turn", id=turn_id, project_id=engagement_id
                        ).model_dump()
                    ],
                    goal_ids=goal_ids,
                    session_ids=session_ids,
                    observed_at=observed_at,
                )
                (await transaction.add(incident))
                event_type = "incident.opened"
            else:
                incident = await transaction.update(
                    ButlerIncident,
                    prior.id,
                    {
                        "status": "open",
                        "acknowledged_at": None,
                        "resolved_at": None,
                        "observed_at": observed_at,
                        "goal_ids": goal_ids,
                        "session_ids": session_ids,
                        "evidence_refs": [
                            ButlerEvidenceRef(
                                kind="harness_turn",
                                id=turn_id,
                                project_id=engagement_id,
                            ).model_dump()
                        ],
                    },
                    expected_revision=prior.revision,
                )
                event_type = "incident.reopened"
            summary = "Harness rate-limit rejection was reported by the vendor."
        (
            await _append_project_event(
                transaction,
                engagement_id=engagement_id,
                event_type=event_type,
                payload=ButlerEventPayload(
                    project_id=engagement_id,
                    source="harness",
                    actor_role="core",
                    summary=summary,
                    metrics={
                        "harness_profile_id": profile_id,
                        "reason_code": "rate_limited",
                    },
                    verification_state="vendor_reported",
                    causal_event_id=activity_event_id,
                    evidence_refs=[
                        ButlerEvidenceRef(
                            kind="incident", id=incident.id, project_id=engagement_id
                        ),
                        ButlerEvidenceRef(
                            kind="harness_turn", id=turn_id, project_id=engagement_id
                        ),
                    ],
                    incident_key=key,
                ),
                idempotency_key=f"harness-rate-limit:{record_id}:{activity_event_id}",
                now=observed_at,
            )
        )
    return True


class HarnessQuotaObserver:
    """Read Codex, Claude and Grok account windows on demand and after use.

    Claude's in-turn rate-limit notices are accepted between reads.
    """

    def __init__(self, store: NebulaStore, runtime_usage: RuntimeUsageService) -> None:
        self.store = store
        self.runtime_usage = runtime_usage
        self._loop: asyncio.AbstractEventLoop | None = None
        self._scheduled: set[asyncio.Task[object]] = set()
        self._inflight: dict[str, asyncio.Task[HarnessQuotaRead]] = {}
        self._recent: dict[str, HarnessQuotaRead] = {}
        self._rate_limit_locks: dict[str, asyncio.Lock] = {}

    async def startup(self) -> None:
        self._loop = asyncio.get_running_loop()

    async def shutdown(self) -> None:
        self._loop = None
        tasks = [*self._scheduled, *self._inflight.values()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._scheduled.clear()
        self._inflight.clear()
        self._rate_limit_locks.clear()

    async def schedule_read(self, profile_id: str) -> None:
        try:
            with self.store.database.read_only():
                profile = await self.store.get(HarnessProfile, profile_id)
        except NotFoundError:
            # diagnostic-expected: the profile may be removed after scheduling;
            # there is no configured harness left to check.
            return
        if not profile.enabled or profile.kind not in ACCOUNT_READ_KINDS:
            return
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._schedule_on_loop, profile_id)

    def _schedule_on_loop(self, profile_id: str) -> None:
        task = create_diagnostic_task(
            self.refresh(profile_id),
            feature="butler",
            event_code="butler.harness_quota_check_failed",
            failure_message="Harness quota could not be checked after use.",
            name=f"nebula-harness-quota-{profile_id[:24]}",
        )
        self._scheduled.add(task)
        task.add_done_callback(async_done_callback(self._scheduled.discard))

    def submit_snapshot(self, profile_id: str, snapshot: HarnessQuotaSnapshot) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._submit_on_loop, profile_id, snapshot)

    def submit_rate_limit(
        self,
        profile_id: str,
        turn_id: str,
        activity_event_id: str,
        observed_at: datetime,
        recovered: bool,
    ) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(
                self._submit_rate_limit_on_loop,
                profile_id,
                turn_id,
                activity_event_id,
                observed_at,
                recovered,
            )

    def _submit_rate_limit_on_loop(
        self,
        profile_id: str,
        turn_id: str,
        activity_event_id: str,
        observed_at: datetime,
        recovered: bool,
    ) -> None:
        task = create_diagnostic_task(
            self._record_rate_limit_serially(
                profile_id, turn_id, activity_event_id, observed_at, recovered
            ),
            feature="butler",
            event_code="butler.harness_rate_limit_record_failed",
            failure_message="A saved harness rate-limit notice could not be retained.",
            name=f"nebula-harness-rate-limit-{profile_id[:24]}",
        )
        self._scheduled.add(task)
        task.add_done_callback(async_done_callback(self._scheduled.discard))

    async def _record_rate_limit_serially(
        self,
        profile_id: str,
        turn_id: str,
        activity_event_id: str,
        observed_at: datetime,
        recovered: bool,
    ) -> None:
        lock = self._rate_limit_locks.setdefault(profile_id, asyncio.Lock())
        async with lock:
            await record_harness_rate_limit(
                self.store,
                profile_id=profile_id,
                turn_id=turn_id,
                activity_event_id=activity_event_id,
                observed_at=observed_at,
                recovered=recovered,
            )

    def _submit_on_loop(self, profile_id: str, snapshot: HarnessQuotaSnapshot) -> None:
        task = create_diagnostic_task(
            record_harness_quota(
                self.store,
                profile_id=profile_id,
                snapshot=snapshot,
            ),
            feature="butler",
            event_code="butler.harness_quota_record_failed",
            failure_message="A reported harness quota window could not be retained.",
            name=f"nebula-harness-quota-record-{profile_id[:24]}",
        )
        self._scheduled.add(task)
        task.add_done_callback(async_done_callback(self._scheduled.discard))

    async def refresh(
        self, profile_id: str, *, force: bool = False
    ) -> HarnessQuotaRead:
        with self.store.database.read_only():
            profile = await self.store.get(HarnessProfile, profile_id)
        if profile.kind not in ACCOUNT_READ_KINDS:
            return await self.runtime_usage.read_harness_quota(
                profile_id, refresh=force
            )
        recent = self._recent.get(profile_id)
        if (
            not force
            and recent is not None
            and recent.checked_at is not None
            and utc_now() - recent.checked_at < AUTO_CHECK_INTERVAL
        ):
            for snapshot in recent.snapshots:
                await record_harness_quota(
                    self.store,
                    profile_id=profile_id,
                    snapshot=snapshot,
                )
            return recent
        task = self._inflight.get(profile_id)
        if task is None:
            task = create_diagnostic_task(
                self._read_and_record(profile_id),
                feature="butler",
                event_code="butler.harness_quota_read_failed",
                failure_message="A shared harness quota read could not be completed or saved.",
                name=f"nebula-harness-quota-read-{profile_id[:24]}",
            )
            self._inflight[profile_id] = task
            task.add_done_callback(
                async_done_callback(
                    lambda completed: (
                        self._inflight.pop(profile_id, None)
                        if self._inflight.get(profile_id) is completed
                        else None
                    )
                )
            )
        return await asyncio.shield(task)

    async def _read_and_record(self, profile_id: str) -> HarnessQuotaRead:
        result = await self.runtime_usage.read_harness_quota(profile_id, refresh=True)
        for snapshot in result.snapshots:
            await record_harness_quota(
                self.store,
                profile_id=profile_id,
                snapshot=snapshot,
            )
        self._recent[profile_id] = result
        return result
