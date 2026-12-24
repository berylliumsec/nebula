"""Reconcile dead launch owners without treating a missing heartbeat as cleanup."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import hashlib
import json
from typing import Any

from .diagnostics import create_diagnostic_task, record_caught_exception
from .domain import utc_now
from .memory_budget import MemoryBudgetService, MemoryJob
from .memory_guard import observe_memory_group
from .memory_policy import (
    MemoryBudgetConflict,
    MemoryEnforcementEvidence,
    MemoryEnforcementUnavailable,
    MemoryLimits,
)
from .podman_memory import is_podman, podman_identity
from .process_identity import (
    launch_owner_ended,
    origin_boot,
    origin_from_previous_boot,
    process_origin,
)


def runner_fingerprint(runner) -> str:
    custom = getattr(runner, "memory_fingerprint", None)
    if custom is not None:
        return custom()
    if runner.profile is None:
        raise MemoryEnforcementUnavailable(
            "the cleanup runner has no explicit identity"
        )
    return hashlib.sha256(
        json.dumps(
            runner.profile.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


async def runner_identity(runner, *, create: bool = False) -> str | None:
    """Docker's persistent daemon ID, or the identity of a local Podman store.

    Only a launch passes ``create``, which marks a new Podman store.
    """
    custom = getattr(runner, "memory_identity", None)
    if custom is not None:
        return await custom()
    if is_podman(runner):
        return await podman_identity(runner, create=create)
    if runner.profile.runtime_type.value != "docker":
        return None
    output, error, code = await runner._capture("info", "--format", "{{json .}}")
    if code:
        raise MemoryEnforcementUnavailable(
            "the original runner authority cannot be verified"
        )
    identity = json.loads(output).get("ID")
    if not isinstance(identity, str) or not 8 <= len(identity) <= 200:
        return None
    return "docker:" + identity


class MemoryReconciler:
    def __init__(
        self,
        service: MemoryBudgetService,
        resolve_runner: Callable[[MemoryJob], Awaitable[Any]],
        *,
        previous_boot_ended: Callable[[str], Awaitable[bool]] | None = None,
    ):
        """`previous_boot_ended(boot)` must confirm that no runtime born on that
        boot still renews a lease; without it, owners from an earlier boot are
        left to a reconciler that can check (the supervisor's)."""
        self.service, self.resolve_runner = service, resolve_runner
        self.previous_boot_ended = previous_boot_ended
        self.task: asyncio.Task | None = None
        self.cursor = ""
        # Runner profiles that did not answer during the current pass.
        self._unreachable: set[str | None] = set()

    async def start(self):
        if self.task is None:
            self.task = create_diagnostic_task(
                self._loop(),
                feature="runtime",
                event_code="memory.reconciliation.failed",
                failure_message="Lost-worker cleanup stopped; unknown groups remain charged.",
                name="memory-reconciliation",
            )

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def _loop(self):
        while True:
            try:
                await self.once()
            except Exception as error:
                # A worker now rides out a short SQL outage instead of
                # restarting; an unreadable pass must not end cleanup for good.
                record_caught_exception(
                    "runtime",
                    "memory.reconciliation.waiting",
                    "Lost-worker cleanup could not read its jobs; the next pass retries.",
                    error,
                    stage="reconciliation",
                )
            await asyncio.sleep(5)

    async def once(self) -> list[str]:
        try:
            # A queued Host command whose worker died never heartbeats again.
            await self.service.cancel_stale_queued()
        except Exception as error:
            record_caught_exception(
                "runtime",
                "memory.reconciliation.stale_queue",
                "Stale queued Host commands could not be removed yet; retried next pass.",
                error,
                stage="reconciliation",
            )
        jobs = await self.service.reconciliation_jobs(after=self.cursor)
        self.cursor = jobs[-1].id if len(jobs) == 64 else ""
        released = []
        self._unreachable.clear()
        for job in jobs:
            try:
                if await self._reconcile(job):
                    released.append(job.id)
            except MemoryBudgetConflict:
                # diagnostic-expected: a concurrent reconciler committed first.
                continue
            except Exception as error:
                # A failed probe never proves that the group is empty. Keep the
                # durable charge and retry independently of other lost jobs.
                record_caught_exception(
                    "runtime",
                    "memory.reconciliation.held",
                    "A lost job remains charged because cleanup could not be verified.",
                    error,
                    stage="reconciliation",
                )
        return released

    async def _reconcile(self, job: MemoryJob) -> bool:
        owner, groups = job.launch_owner, job.launch_groups
        if owner is None:
            return False
        if not launch_owner_ended(
            owner.process_origin, owner.process_id, owner.process_birth
        ):
            return await self._reconcile_abandoned(job)
        if origin_from_previous_boot(owner.process_origin, process_origin()):
            # Its kernel is gone on this host, but a live lease from that boot
            # means another host sharing this database may still run it.
            boot = origin_boot(owner.process_origin)
            if (
                boot is None
                or self.previous_boot_ended is None
                or not await self.previous_boot_ended(boot)
            ):
                return False
        if job.state == "reserved" and groups is None and job.evidence is None:
            # No external create can precede the committed STARTING transition.
            # Recheck the exact owner and revision inside the release transaction.
            await self.service.release_prelaunch(
                job.id, job.revision, owner=owner, owner_dead=True
            )
            return True
        # Before group creation is acknowledged the daemon may still accept an
        # in-flight create request. Absence alone cannot free that reservation.
        if groups is None:
            if job.state != "uncertain":
                await self.service.worker_lost(job.id, job.revision)
            return False
        runner = await self.resolve_runner(job)
        if runner_fingerprint(runner) != owner.runner_fingerprint:
            raise MemoryEnforcementUnavailable(
                "the owning runner configuration changed; retain the reservation"
            )
        healthy, detail = await runner.available()
        if not healthy:
            raise MemoryEnforcementUnavailable(detail)
        if (
            owner.runner_identity is None
            or await runner_identity(runner) != owner.runner_identity
        ):
            raise MemoryEnforcementUnavailable(
                "the owning daemon identity is unavailable or changed; retain the reservation"
            )
        job = await self.service.worker_lost(job.id, job.revision)
        if getattr(runner, "memory_fingerprint", None) is not None:
            return await self._reconcile_host(job, runner, owner.runner_identity)
        raw, error, code = await runner._capture(
            "inspect", groups.group_id, "--format", "{{json .}}"
        )
        document = None
        if code:
            if "no such" not in (raw + error).lower():
                raise MemoryEnforcementUnavailable(
                    "the owning group cannot be inspected"
                )
        else:
            document = json.loads(raw)
            if (
                document.get("Id", document.get("ID")) != groups.group_id
                or document.get("Config", {}).get("Labels", {}).get("nebula.memory.job")
                != job.id
            ):
                raise MemoryEnforcementUnavailable(
                    "the group does not belong to this lost job"
                )
        old = job.evidence
        limits = old.applied if old else job.snapshot.limits
        drift = False
        sample = None
        if document is not None and is_podman(runner):
            sample = await observe_memory_group(runner, job.id, groups.group_id)
        if sample is not None:
            if sample.applied in (limits, job.pending_limits):
                limits = sample.applied
            else:
                drift = True
        elif old is not None and is_podman(runner):
            # An ended Podman group only records its launch limits. The last
            # kernel readback stands unless a change was still in flight.
            drift = job.pending_limits is not None
        elif document is not None:
            config = document.get("HostConfig", {})
            maximum, combined = config.get("Memory"), config.get("MemorySwap")
            if (
                type(maximum) is not int
                or type(combined) is not int
                or combined < maximum
            ):
                raise MemoryEnforcementUnavailable(
                    "the lost group's limits cannot be verified"
                )
            observed = MemoryLimits(max_bytes=maximum, swap_bytes=combined - maximum)
            if observed not in (
                old.applied if old else job.snapshot.limits,
                job.pending_limits,
            ):
                drift = True
            else:
                limits = observed
        await runner._force_remove(groups.group_id, require_removed=True)
        for helper_id in groups.auxiliary_group_ids:
            await runner._force_remove(helper_id, require_removed=True)
        if await runner_identity(runner) != owner.runner_identity:
            raise MemoryEnforcementUnavailable(
                "runner authority changed during cleanup; retain the reservation"
            )
        current = await self.service.get_job(job.id)
        if current.state == "finished":
            return True
        if old is None:
            await self.service.unstarted_cleanup(
                job.id,
                current.revision,
                group_id=groups.group_id,
                detail="Dead launch owner; unreleased group and helpers verified removed.",
                verified_empty=True,
            )
        else:
            kills = max(
                old.oom_kill_count or 0, (sample and sample.oom_kill_count) or 0
            )
            oom = kills > 0 or (
                document is not None
                and document.get("State", {}).get("OOMKilled") is True
            )
            await self.service.finish(
                job.id,
                current.revision,
                MemoryEnforcementEvidence(
                    application_uncertain=drift,
                    job_id=job.id,
                    group_id=groups.group_id,
                    applied=limits,
                    protected_process_tree=True,
                    group_empty=True,
                    auxiliary_group_ids=groups.auxiliary_group_ids,
                    auxiliary_groups_empty=True,
                    oom_kill_count=max(kills, 1) if oom else 0,
                    oom_victim_confirmed=oom,
                    peak_bytes=old.peak_bytes,
                    current_bytes=0,
                    observed_at=utc_now().isoformat(),
                    termination_reason="memory_limit_exceeded"
                    if oom
                    else "worker_lost",
                    detail=(
                        "Applied limits were uncertain; last verified limits retained. "
                        if drift
                        else ""
                    )
                    + "Dead launch owner; immutable workload and helper groups verified removed. Explicit retry required.",
                ),
            )
        return True

    async def _reconcile_abandoned(self, job: MemoryJob) -> bool:
        """Settle a host or SSH job its live owner lost track of.

        When the runner cannot be reached while a command ends (an SSH host
        reboots or drops off the network), the owner marks the job uncertain
        and never retries, although the owner itself is Core's long-lived
        worker. The owner is alive, so nothing is killed here: the runner must
        report the group gone, or empty with no limit change in flight. A
        failed live limit change also leaves a job uncertain while its worker
        still uses the group between commands.
        """
        from .host_memory_client import HOST_RUNNER_PROFILE_ID
        from .ssh_memory_client import alias_for_profile

        owner, profile_id = job.launch_owner, job.snapshot.profile_id
        if (
            job.state != "uncertain"
            or job.launch_groups is None
            or owner is None
            or owner.runner_identity is None
            or profile_id in self._unreachable
            or (
                profile_id != HOST_RUNNER_PROFILE_ID
                and alias_for_profile(profile_id) is None
            )
        ):
            return False
        runner = await self.resolve_runner(job)
        if runner_fingerprint(runner) != owner.runner_fingerprint:
            return False
        healthy, _detail = await runner.available()
        if not healthy:
            # Expected while the host is down. Its other jobs wait for the
            # next pass too, instead of one connection timeout each.
            self._unreachable.add(profile_id)
            return False
        if await runner_identity(runner) != owner.runner_identity:
            return False
        report = await runner.observe(job.id)
        if report is not None and (
            report.get("populated") is not False or job.pending_limits is not None
        ):
            return False
        return await self._reconcile_host(
            job, runner, owner.runner_identity, lost="Runner connection was lost"
        )

    async def _reconcile_host(
        self,
        job: MemoryJob,
        runner,
        identity: str,
        *,
        lost: str = "Dead launch owner",
    ) -> bool:
        """Remove a lost job's protected host group and settle with its proof.

        The group name is derived from the job identity. ``remove`` kills every
        process in it and reports empty only after the kernel removed it, so an
        absent group is itself proof that no descendant survives.
        """
        from .host_memory_client import host_evidence, host_limits

        report = await runner.remove(job.id)
        if await runner_identity(runner) != identity:
            raise MemoryEnforcementUnavailable(
                "runner authority changed during cleanup; retain the reservation"
            )
        current = await self.service.get_job(job.id)
        if current.state == "finished":
            return True
        old = current.evidence
        if old is None:
            await self.service.unstarted_cleanup(
                job.id,
                current.revision,
                group_id=report["group_id"],
                detail=f"{lost}; host memory group verified removed before release.",
                verified_empty=True,
            )
            return True
        limits = old.applied
        drift = False
        if "max_bytes" in report:
            observed = host_limits(report)
            if observed == current.pending_limits:
                limits = observed
            elif observed != old.applied:
                drift = True
        oom = type(report.get("oom_kill_count")) is int and report["oom_kill_count"] > 0
        evidence = host_evidence(
            {
                **report,
                "max_bytes": limits.max_bytes,
                "swap_bytes": limits.swap_bytes,
                "high_bytes": limits.high_bytes,
            },
            job.id,
            termination_reason="memory_limit_exceeded" if oom else "worker_lost",
            detail=(
                "Applied limits were uncertain; last verified limits retained. "
                if drift
                else ""
            )
            + f"{lost}; host memory group and every descendant verified removed. Explicit retry required.",
            peak_bytes=old.peak_bytes,
        ).model_copy(update={"application_uncertain": drift})
        await self.service.finish(job.id, current.revision, evidence)
        return True
