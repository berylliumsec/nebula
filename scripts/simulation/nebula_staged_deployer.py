"""Resumable supervisor deployment. Code rollback never restores application data."""

from __future__ import annotations

import re

import hashlib
import time
from typing import Callable
from urllib.error import HTTPError
from uuid import uuid4

# Core's definite refusal for a stale expected revision: nothing changed, and a
# request that depends only on the current state may read it and ask again.
_DEPLOYMENT_CHANGED = "DeploymentChanged"
_CHANGED_RETRIES = 5
_ATTEMPT_HISTORY = 8


# Core's handoff blocker for an idle harness session it cannot restore.
IDLE_UNRESTORABLE_SESSION = re.compile(
    r"harness_sessions \S+ remains idle; its restoration is unavailable"
)

# Handoff blockers that never clear while the source runs. Core refuses the
# whole inventory past these bounds, and only a bulk settlement (which
# expired-owner recovery performs) brings the count back under them.
STRUCTURAL_BLOCKERS = (
    IDLE_UNRESTORABLE_SESSION,
    re.compile(
        r"More than 100 active project records need reconciliation; .*"
    ),
    re.compile(r"More than 100 resident resources require this project; .*"),
)

# A durable record Core cannot move to another worker. It clears only when the
# work it describes ends on the source (a tool call of a turn still running),
# and a record left by work that already stopped never clears. One that stays
# exactly the same for STRUCTURAL_SETTLE_SECONDS is treated as structural.
UNRESTORABLE_RECORD = re.compile(
    r"\S+ \S+ remains \S+; its restoration is unavailable"
)
STRUCTURAL_SETTLE_SECONDS = 30

# Core's notes that one inventory pass raced a write; the next pass reruns it.
# They say nothing about whether the project can drain.
INVENTORY_RETRY = re.compile(
    r"(Project|Compute jobs) changed during handoff inventory; retry"
)


class OperationNotSent(RuntimeError):
    """No attempt to submit this operation reached Core."""


class StagedDeployer:
    def __init__(
        self,
        record: dict,
        *,
        get: Callable,
        post: Callable,
        save: Callable,
        verify: Callable,
        activate_host: Callable[[str], dict] | None = None,
        migration_status: Callable[[str], dict] | None = None,
        reconcile_operation: Callable[[str], dict] | None = None,
        handoff_grace_seconds: float | None = None,
        recovery_wait_seconds: float = 300,
        poll_seconds: float = 5,
        handoff_concurrency: int = 1,
        not_serving: Callable[[str], str | None] | None = None,
        serving_wait_seconds: float = 600,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.record, self.get, self.post, self.save, self.verify = (
            record,
            get,
            post,
            save,
            verify,
        )
        self.activate_host = activate_host
        self.migration_status = migration_status
        self.reconcile_operation = reconcile_operation
        # With a grace period, a deployment never stops on a project: a source
        # that has not handed off in time is stopped, Core recovers its
        # projects the way it recovers a crashed worker, and the deployer
        # adopts that recovery. None keeps the older wait-and-report run.
        self.handoff_grace_seconds = handoff_grace_seconds
        self.recovery_wait_seconds = recovery_wait_seconds
        self.poll_seconds = poll_seconds
        # How many projects may be mid-handoff at once. Each in-flight project
        # holds one extra target worker until its source retires; Core drains
        # and verifies every project independently.
        if handoff_concurrency < 1:
            raise ValueError("handoff_concurrency must be at least 1")
        self.handoff_concurrency = handoff_concurrency
        # Why a project does not answer requests yet, or None once it does.
        self.not_serving = not_serving
        self.serving_wait_seconds = serving_wait_seconds
        self.clock, self.sleep = clock, sleep
        # Steps sent during this run. A refusal or an unknown outcome is
        # reported once; the operator's next run moves it forward.
        self._sent: set[str] = set()

    def _journal(self, action: str, version: str) -> dict:
        journal = self.record.get("runtime_deployment")
        if journal and journal.get("state") != "complete":
            if (
                action == "rollback"
                and journal.get("action") == "promote"
                and journal.get("previous") == version
            ):
                return self._supersede(journal, version)
            if (journal.get("action"), journal.get("version")) != (action, version):
                raise RuntimeError(
                    "Another deployment needs reconciliation before starting this request"
                )
            return journal
        journal = {
            "id": uuid4().hex,
            "action": action,
            "version": version,
            "previous": self.record.get("active"),
            "state": "running",
            "steps": {},
        }
        self.record["runtime_deployment"] = journal
        self.save(self.record)
        return journal

    def _supersede(self, promotion: dict, version: str) -> dict:
        """Start a code rollback that replaces an unfinished promotion.

        The promotion's own steps stay with the rollback as its audit trail.
        Every project, API, and host state the promotion reached is read again
        from Core by the rollback, which moves each part back to ``version``.
        """
        # A status snapshot cannot prove a still-running operation will not
        # acquire a worker or commit a migration after this check. Require the
        # original requests to finish before changing the deployment target.
        for step, entry in promotion.get("steps", {}).items():
            operation_id = entry.get("operation_id")
            if not isinstance(operation_id, str):
                raise RuntimeError(
                    "Promotion has an incomplete operation identity; rollback remains held"
                )
            if entry.get("dispatched") is False:
                continue  # Never sent, so Core has no outcome to finish.
            try:
                receipt = self.get("deployment/operations/" + operation_id)
            except HTTPError as error:
                if error.code != 409:
                    raise
                # Core has no such operation, but the request may have been
                # sent. That does not prove it had no effect.
                raise RuntimeError(
                    f"Core has no record of promotion operation {operation_id}, "
                    "which may have been sent; run the same promotion again to "
                    "settle it before rollback"
                ) from error
            if (
                isinstance(receipt, dict)
                and receipt.get("state") == "uncertain"
                and self.reconcile_operation is not None
            ):
                receipt = self.reconcile_operation(operation_id)
            if (
                not isinstance(receipt, dict)
                or receipt.get("operation_id") != operation_id
                or receipt.get("state") not in {"succeeded", "failed"}
            ):
                raise RuntimeError(
                    f"Promotion operation {operation_id} must finish or be reconciled before rollback"
                )
            entry["receipt"] = receipt
        self.save(self.record)
        journal = {
            "id": uuid4().hex,
            "action": "rollback",
            "version": version,
            "previous": self.record.get("active"),
            "state": "running",
            "steps": {},
            "superseded": promotion,
        }
        self.record["runtime_deployment"] = journal
        self.save(self.record)
        return journal

    def _attempt(
        self,
        journal: dict,
        step: str,
        action: str,
        parameters: dict,
        previous: dict | None = None,
    ) -> dict:
        operation_id = journal["id"] + ":" + step.replace("/", ":")
        entry = {
            "operation_id": operation_id,
            "action": action,
            "parameters": parameters,
            "dispatched": False,
        }
        if previous is not None:
            # A new operation ID: Core never dispatches a saved ID twice.
            attempt = int(previous.get("attempt", 1)) + 1
            history = list(previous.get("attempts", []))
            history.append(
                {
                    key: previous[key]
                    for key in ("operation_id", "parameters", "receipt", "settled")
                    if key in previous
                }
            )
            entry.update(
                operation_id=f"{operation_id}:attempt-{attempt}",
                attempt=attempt,
                attempts=history[-_ATTEMPT_HISTORY:],
            )
        journal["steps"][step] = entry
        self.save(self.record)
        return entry

    def _operation(
        self,
        journal: dict,
        step: str,
        action: str,
        parameters: dict | Callable[[], dict],
        *,
        effect: Callable[[dict], dict | None] | None = None,
        absent: Callable[[dict], bool] | None = None,
    ) -> dict:
        """Run one journaled step and return Core's authoritative result.

        ``parameters`` is a dict, or a callable that reads them afresh (a
        revision, for example) for each new attempt. An attempt's parameters
        never change once journaled, and its saved receipt makes a lost reply
        safe to send again. A step whose receipt is not ``succeeded`` moves on
        only with Core's evidence, on the operator's next run:

        * ``failed``: Core proved that the request had no effect, so it is
          asked again under a new operation ID. ``DeploymentChanged`` is asked
          again at once with a freshly read revision.
        * ``uncertain``: ``effect`` settles the step when fresh deployment
          status shows its effect. An absent effect alone cannot prove an
          in-flight request has ended, so it stays held until its original
          receipt confirms completion or a definite no-effect refusal.
        """
        read = parameters if callable(parameters) else (lambda: parameters)
        entry = journal["steps"].get(step)
        if entry is None:
            entry = self._attempt(journal, step, action, read())
        elif isinstance(entry.get("settled"), dict):
            return entry["settled"]["result"]
        elif step not in self._sent:
            receipt = entry.get("receipt")
            outcome = receipt.get("state") if isinstance(receipt, dict) else None
            if outcome in {"running", "uncertain"}:
                # A previous unknown result can become confirmed after the
                # caller disconnected. Read the original immutable receipt
                # before relying on indirect status evidence or retrying.
                observed = self.get("deployment/operations/" + entry["operation_id"])
                if (
                    not isinstance(observed, dict)
                    or observed.get("operation_id") != entry["operation_id"]
                ):
                    raise RuntimeError(
                        "Deployment operation readback identifies another request"
                    )
                if (
                    observed.get("state") == "uncertain"
                    and self.reconcile_operation is not None
                ):
                    observed = self.reconcile_operation(entry["operation_id"])
                    if (
                        not isinstance(observed, dict)
                        or observed.get("operation_id") != entry["operation_id"]
                    ):
                        raise RuntimeError("Reconciliation returned another operation")
                entry["receipt"] = receipt = observed
                outcome = observed.get("state")
                self.save(self.record)
            if outcome == "succeeded":
                result = receipt.get("result")
                if not isinstance(result, dict):
                    raise RuntimeError("Reconciled operation omitted its result")
                return result
            if outcome == "failed":
                entry = self._attempt(journal, step, action, read(), entry)
            elif outcome == "uncertain":
                status = self._status()
                evidence = effect(status) if effect is not None else None
                if evidence is not None:
                    entry["settled"] = {
                        "by": "deployment_status",
                        "evidence": evidence,
                        "result": evidence,
                        "revision": status.get("revision"),
                    }
                    self.save(self.record)
                    return evidence
                if absent is not None and absent(status):
                    raise RuntimeError(
                        f"Deployment operation {entry['operation_id']} ({action}) has no observed effect "
                        "but its original request is still uncertain; wait for terminal reconciliation"
                    )
                else:
                    raise RuntimeError(
                        f"Deployment operation {entry['operation_id']} ({action}) "
                        "is uncertain, and deployment status neither shows its "
                        "effect nor proves it absent; no new effect is issued. "
                        "Read this operation and deployment status, resolve its reported "
                        "blocker, then rerun the same deployment command"
                    )
        for retry in range(_CHANGED_RETRIES + 1):
            receipt = self._send(entry)
            changed = (
                receipt.get("state") == "failed"
                and (receipt.get("result") or {}).get("error_type")
                == _DEPLOYMENT_CHANGED
            )
            if not changed or not callable(parameters) or retry == _CHANGED_RETRIES:
                break
            entry = self._attempt(journal, step, action, read(), entry)
        self._sent.add(step)
        if receipt.get("state") != "succeeded":
            detail = (receipt.get("result") or {}).get(
                "detail", "Read fresh deployment status before continuing"
            )
            raise RuntimeError(
                "Deployment operation " + str(receipt.get("state")) + ": " + detail
            )
        result = receipt.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("Deployment operation omitted its authoritative result")
        return result

    def _send(self, entry: dict) -> dict:
        # Saved before sending: a run that stops here leaves an unknown outcome.
        # An entry without the mark predates it and may have been sent before.
        first = entry.get("dispatched") is False
        entry["dispatched"] = True
        self.save(self.record)
        try:
            receipt = self.post(
                "deployment/operations",
                {key: entry[key] for key in ("operation_id", "action", "parameters")},
            )
        except OperationNotSent:
            if first:
                entry["dispatched"] = False
                self.save(self.record)
            raise
        if (
            not isinstance(receipt, dict)
            or receipt.get("operation_id") != entry["operation_id"]
        ):
            raise RuntimeError("Deployment operation returned an unrelated receipt")
        entry["receipt"] = receipt
        self.save(self.record)
        return receipt

    def _status(self) -> dict:
        status = self.get("deployment/status")
        if (
            not isinstance(status, dict)
            or status.get("protocol") != "nebula.runtime/v1"
        ):
            raise RuntimeError(
                "The live service does not provide the supervisor deployment protocol"
            )
        return status

    @staticmethod
    def _retired(runtime_id: str) -> Callable[[dict], dict | None]:
        """Settle a retirement when Core lists no live incarnation for it."""

        def effect(status: dict) -> dict | None:
            processes = status.get("processes")
            if not isinstance(processes, list) or any(
                isinstance(row, dict) and row.get("runtime_id") == runtime_id
                for row in processes
            ):
                return None
            return {"runtime_id": runtime_id, "state": "retired"}

        return effect

    @staticmethod
    def _retirement_uncertain(journal: dict, runtime_id: str) -> bool:
        """Whether this deployment's own retirement still lacks an outcome.

        Such a step is settled from Core's receipt or status, never sent again,
        so a completed deployment does not keep an uncertain step.
        """

        return any(
            step.get("action") == "retire"
            and step.get("parameters") == {"runtime_id": runtime_id}
            and (step.get("receipt") or {}).get("state") == "uncertain"
            and "settled" not in step
            for step in journal.get("steps", {}).values()
        )

    @staticmethod
    def _unowned_old_workers(status: dict, version: str) -> list[str]:
        """Execution workers of another version that own no project."""
        processes = status.get("processes")
        if not isinstance(processes, list):
            return []
        owners = {
            row.get("runtime_id")
            for row in status.get("projects", [])
            if isinstance(row, dict) and row.get("runtime_id")
        }
        return sorted(
            row["runtime_id"]
            for row in processes
            if isinstance(row, dict)
            and row.get("role") == "execution"
            and isinstance(row.get("runtime_id"), str)
            and row.get("version") != version
            and row["runtime_id"] not in owners
        )

    @staticmethod
    def _no_unowned_worker(status: dict, version: str, journaled: set) -> bool:
        """Prove that an unconfirmed worker start left no process behind.

        Core lists every unretired process. Only when no unowned execution
        process of ``version`` is reserved, starting, ready, unreachable or
        still aborting, apart from targets this deployment already holds, can
        the start be asked again without a second worker.
        """
        processes = status.get("processes")
        if not isinstance(processes, list):
            return False
        owners = {
            row.get("runtime_id")
            for row in status.get("projects", [])
            if isinstance(row, dict)
        }
        return not any(
            isinstance(row, dict)
            and row.get("role") == "execution"
            and row.get("version") == version
            and row.get("runtime_id") not in owners
            and row.get("runtime_id") not in journaled
            for row in processes
        )

    @staticmethod
    def _handoff_absent(
        status: dict, project_id: str, source_id: str, fence: int, version: str
    ) -> bool:
        """Prove that an unconfirmed handoff request never took effect.

        The source still owns the project under the exact fencing token the
        deployment journaled, and no transfer toward ``version`` is recorded.
        """
        project = next(
            (
                row
                for row in status.get("projects", [])
                if isinstance(row, dict) and row.get("project_id") == project_id
            ),
            None,
        )
        return (
            project is not None
            and project.get("runtime_id") == source_id
            and project.get("fencing_token") == fence
            and (
                project.get("phase") is None
                or project.get("phase") == "verified"
                and project.get("target_version") != version
            )
        )

    @staticmethod
    def _superseded_leftovers(superseded, status: dict, own: set) -> list[str]:
        """Runtimes a replaced promotion journaled that no longer have work.

        A source qualifies once its project's ownership moved past the fence
        the promotion journaled; a prepared target once it owns no project.
        Runtimes the promotion already retired, runtimes owning a project,
        and this rollback's own sources and targets are left alone.
        """
        if not isinstance(superseded, dict):
            return []
        rows = {
            row.get("project_id"): row
            for row in status.get("projects", [])
            if isinstance(row, dict)
        }
        owners = {row.get("runtime_id") for row in rows.values()}
        fences = superseded.get("source_fencing_by_project", {})
        targets = superseded.get("target_runtime_by_project", {})
        retired = {
            (entry.get("parameters") or {}).get("runtime_id")
            for key, entry in superseded.get("steps", {}).items()
            if key.startswith(("retire/", "retire-unused-target/"))
            and (entry.get("receipt") or {}).get("state") == "succeeded"
        }
        listed = status.get("processes")
        live = (
            {row.get("runtime_id") for row in listed if isinstance(row, dict)}
            if isinstance(listed, list)
            else None
        )
        candidates = []
        for project_id, source in superseded.get(
            "source_runtime_by_project", {}
        ).items():
            row = rows.get(project_id)
            if row is not None and row.get("phase") not in (None, "verified"):
                continue
            if row is None or row.get("fencing_token", 0) > fences.get(project_id, 0):
                candidates.append(source)
            candidates.append(targets.get(project_id))
        return [
            runtime_id
            for runtime_id in dict.fromkeys(candidates)
            if isinstance(runtime_id, str)
            and runtime_id not in retired
            and runtime_id not in owners
            and runtime_id not in own
            and (live is None or runtime_id in live)
        ]

    def _stage_and_promote_api(
        self, journal: dict, version: str, *, migrate: bool = True
    ) -> None:
        release, digest = self.verify(version)
        self._operation(
            journal,
            "stage",
            "stage",
            {"source": str(release), "manifest_sha256": digest},
        )
        if migrate:

            def migration_effect(_status):
                if self.migration_status is None:
                    return None
                observed = self.migration_status(version)
                if (
                    isinstance(observed, dict)
                    and observed.get("version") == version
                    and isinstance(observed.get("target_head"), str)
                    and observed.get("current_head") == observed["target_head"]
                ):
                    return {**observed, "state": "current"}
                return None

            self._operation(
                journal,
                "migrate",
                "migrate",
                lambda: {
                    "version": version,
                    "expected_revision": self._status()["revision"],
                },
                effect=migration_effect if self.reconcile_operation is None else None,
            )
        # Reconcile a lost API promotion result before replaying its earlier
        # host activation. That replay must retain the original activation
        # invariant unless this journal proves its own later promotion.
        promotion = journal["steps"].get("promote-api")
        if (
            isinstance(promotion, dict)
            and (promotion.get("receipt") or {}).get("state") == "uncertain"
            and self._status().get("api_version") == version
        ):
            promotion["settled"] = {
                "by": "deployment_status",
                "result": {"api_version": version},
                "evidence": {"api_version": version},
            }
            self.save(self.record)
        if self.activate_host is not None:
            activation_entry = journal.get("host_activation")
            if (
                not isinstance(activation_entry, dict)
                or activation_entry.get("version") != version
            ):
                prior_activation = self.record.get("host_activation")
                operation_id = (
                    prior_activation.get("operation_id")
                    if isinstance(prior_activation, dict)
                    and prior_activation.get("version") == version
                    and isinstance(prior_activation.get("operation_id"), str)
                    else journal["id"] + ":host-activation"
                )
                activation_entry = {
                    "version": version,
                    "operation_id": operation_id,
                    "state": "requested",
                }
                journal["host_activation"] = activation_entry
                self.save(self.record)
            elif activation_entry.get("state") not in {"requested", "complete"}:
                raise RuntimeError("Host activation journal needs reconciliation")
            activation = self.activate_host(version)
            if (
                not isinstance(activation, dict)
                or activation.get("status") != "host_activated"
                or activation.get("version") != version
                or activation.get("health_commit") != version
                or activation.get("operation_id")
                != activation_entry.get("operation_id")
            ):
                raise RuntimeError(
                    "Host activation omitted its version-pinned verified readback"
                )
            activation_entry["state"] = "complete"
            activation_entry["result"] = activation
            self.save(self.record)

        def prepared_api(status):
            processes = status.get("processes")
            if not isinstance(processes, list):
                return None
            candidates = [
                row
                for row in processes
                if isinstance(row, dict)
                and row.get("role") == "api"
                and row.get("version") == version
            ]
            if len(candidates) == 1 and candidates[0].get("ready_verified") is True:
                return {"runtime_id": candidates[0]["runtime_id"]}
            return None

        def no_api_process(status):
            processes = status.get("processes")
            return isinstance(processes, list) and not any(
                isinstance(row, dict)
                and row.get("role") == "api"
                and row.get("version") == version
                for row in processes
            )

        api = self._operation(
            journal,
            "api",
            "prepare_api",
            {"version": version},
            effect=prepared_api,
            absent=no_api_process,
        )
        self._operation(
            journal,
            "promote-api",
            "promote_api",
            lambda: {
                "runtime_id": api["runtime_id"],
                "expected_revision": self._status()["revision"],
            },
            effect=lambda status: (
                {"api_version": version}
                if status.get("api_version") == version
                else None
            ),
        )
        if self._status().get("api_version") != version:
            raise RuntimeError(
                "The supervisor has not confirmed the selected API version"
            )
        self.record["active"] = version
        self.save(self.record)

    @staticmethod
    def _targeted(version: str) -> Callable[[dict], dict | None]:
        return lambda status: (
            {"target_execution_version": version}
            if status.get("target_execution_version") == version
            else None
        )

    @staticmethod
    def _execution_staged(status: dict, version: str) -> dict | None:
        """Hold execution while two other versions keep their workers resident.

        Core refuses to target a release that would be a third resident
        execution version, because no worker could start as it. The promoted
        API stays; rerunning the deployment targets the release once an older
        version has retired.
        """
        resident = status.get("resident_versions", [])
        if version not in resident and len(resident) >= 2:
            pins = StagedDeployer._version_pins(status, resident)
            held = "; ".join(
                f"version {pin['version']} is kept by "
                + (
                    ", ".join(
                        project["project_id"]
                        + (
                            f" (handoff {project['phase']})"
                            if project.get("phase") not in (None, "verified")
                            else ""
                        )
                        for project in pin["projects"]
                    )
                    or "no project"
                )
                + (
                    " and unowned worker(s) " + ", ".join(pin["unowned_runtime_ids"])
                    if pin["unowned_runtime_ids"]
                    else ""
                )
                for pin in pins
            )
            return {
                "status": "api_promoted_execution_staged",
                "commit": version,
                "detail": (
                    f"Release {version} is staged for execution: versions "
                    f"{', '.join(resident)} are resident and at most two can "
                    "run at once, so no project can switch to it yet. "
                    f"{held}. Move every project off one of those versions "
                    "(finish the deployment that targeted the other one, or let "
                    "them go idle so their workers retire), retire its unowned "
                    "workers, then rerun this deployment. The promoted API stays."
                ),
                "blockers": pins,
                "deployment": status,
            }
        return None

    @staticmethod
    def _version_pins(status: dict, resident: list) -> list[dict]:
        """Projects and unowned workers keeping each resident version."""
        rows = [row for row in status.get("projects", []) if isinstance(row, dict)]
        owners = {row.get("runtime_id") for row in rows if row.get("runtime_id")}
        processes = [
            row
            for row in status.get("processes", [])
            if isinstance(row, dict) and row.get("role") == "execution"
        ]
        return [
            {
                "version": version,
                "projects": [
                    {
                        "project_id": row.get("project_id"),
                        "runtime_id": row.get("runtime_id"),
                        "phase": row.get("phase"),
                        "blockers": row.get("blockers") or [],
                    }
                    for row in rows
                    if row.get("runtime_id") and row.get("runtime_version") == version
                ],
                "unowned_runtime_ids": [
                    row.get("runtime_id")
                    for row in processes
                    if row.get("version") == version
                    and row.get("runtime_id") not in owners
                ],
            }
            for version in resident
        ]

    def promote(self, version: str) -> dict:
        """Promote ``version``; the result reports each phase's seconds."""
        started = self.clock()
        timings: list[dict] = []

        def lap(name: str, since: float) -> float:
            now = self.clock()
            timings.append({"step": name, "seconds": round(now - since, 1)})
            return now

        def timed(result: dict) -> dict:
            return {
                **result,
                "timings": {
                    "steps": timings,
                    "total_seconds": round(self.clock() - started, 1),
                },
            }

        journal = self._journal("promote", version)
        self._stage_and_promote_api(journal, version)
        mark = lap("stage_migrate_host_and_api", started)
        staged = self._execution_staged(self._status(), version)
        if staged is not None:
            return timed(staged)
        self._operation(
            journal,
            "target",
            "target_execution",
            {"version": version},
            effect=self._targeted(version),
        )
        mark = lap("target_execution", mark)
        result = self._settle_projects(journal, version)
        mark = lap("project_handoffs", mark)
        if self.not_serving is not None and result.get("status") == "promoted":
            result = self._confirm_serving(result)
            lap("projects_serving", mark)
        return timed(result)

    def rollback(self, version: str) -> dict:
        """Move host, API, target, and projects back to ``version``.

        It resumes its own journal, or replaces a promotion that has not
        finished and was started from ``version``.
        """
        journal = self._journal("rollback", version)
        self._stage_and_promote_api(journal, version, migrate=False)
        staged = self._execution_staged(self._status(), version)
        if staged is not None:
            return staged
        rolled_back = self._targeted(version)
        self._operation(
            journal,
            "target",
            "rollback_code",
            lambda: {
                "version": version,
                "expected_revision": self._status()["revision"],
            },
            effect=lambda status: (
                rolled_back(status) if status.get("api_version") == version else None
            ),
        )
        return self._confirm_serving(self._settle_projects(journal, version))

    def _confirm_serving(self, result: dict) -> dict:
        """Report ``promoted`` only once every owned project answers requests.

        Core records a handoff or recovery as ``verified`` before it activates
        the new worker, and a large project can take minutes to start after
        that. Deployment status alone does not settle it: its execution state
        is an audit reading that can be old or absent. So each owned project
        is asked itself. The move is complete and journaled either way; a
        project that stays silent past the bound is named in the result.
        """
        if self.not_serving is None or result.get("status") != "promoted":
            return result
        deadline = self.clock() + self.serving_wait_seconds
        # The worker each project answered from; a new owner is asked again.
        served: dict[str, str] = {}
        while True:
            silent: list[dict] = []
            try:
                for project in self._status().get("projects", []):
                    project_id = project.get("project_id")
                    runtime_id = project.get("runtime_id")
                    # A project without a worker is idle; a read never starts one.
                    if not runtime_id or served.get(project_id) == runtime_id:
                        continue
                    detail = self.not_serving(project_id)
                    if detail is None:
                        served[project_id] = runtime_id
                        continue
                    silent.append(
                        {
                            "project_id": project_id,
                            "runtime_id": runtime_id,
                            "detail": detail,
                        }
                    )
            except (RuntimeError, OSError) as error:
                # The promotion already finished, so an unreadable status is
                # reported with it instead of failing the run.
                silent.append(
                    {"detail": f"Deployment status could not be read: {error}"[:1000]}
                )
            if not silent:
                return result
            if self.clock() >= deadline:
                return {
                    **result,
                    "status": "promoted_not_serving",
                    "not_serving": silent,
                }
            self.sleep(self.poll_seconds)

    def _settle_projects(self, journal: dict, version: str) -> dict:
        """Keep moving projects in this run until none is left waiting.

        Without a grace period this is one pass, as before. With one, the
        deployer polls: each project gets the grace period to hand off, its
        source is then stopped, and Core's recovery is adopted. The run ends
        only when the remaining wait has made no progress for longer than a
        grace period plus the recovery bound.
        """
        result = self._move_projects(journal, version)
        if self.handoff_grace_seconds is None:
            return result
        bound = self.handoff_grace_seconds + self.recovery_wait_seconds
        deadline = self.clock() + bound
        previous = None
        while result.get("status") == "waiting_for_handoffs":
            observed = repr((result.get("pending"), result.get("pinned")))
            if observed != previous:
                previous, deadline = observed, self.clock() + bound
            if self.clock() >= deadline:
                break
            self.sleep(self.poll_seconds)
            # Each pass reads every saved receipt again, like a new run.
            self._sent.clear()
            result = self._move_projects(journal, version)
        return result

    def _move_projects(self, journal: dict, version: str) -> dict:
        status = self._status()
        staged = self._execution_staged(status, version)
        if staged is not None:
            return staged
        projects = status.get("projects", [])
        if len(projects) > 10_000:
            raise RuntimeError(
                "Deployment project inventory exceeds its reviewed bound"
            )
        sources = journal.setdefault("source_runtime_ids", [])
        source_by_project = journal.setdefault("source_runtime_by_project", {})
        source_fence_by_project = journal.setdefault("source_fencing_by_project", {})
        target_by_project = journal.setdefault("target_runtime_by_project", {})
        pinned: list[dict] = []
        # Projects still mid-handoff after this pass, and the ones that count
        # against handoff_concurrency. A project that waits never blocks the
        # others: the pass moves on and reports every waiting project.
        pending: list[dict] = []
        held: set[str] = set()
        in_flight: set[str] = set()

        def hold(project_id, row, *, counts=True):
            # A project whose source was stopped, or that Core is recovering,
            # no longer needs a deployer slot: Core's expired-owner recovery
            # does the rest on its own worker, and the target this deployment
            # prepared for it waits idle (~256 MiB) until it is retired.
            # Counting it held the next projects back for the whole recovery.
            if counts:
                in_flight.add(project_id)
            if project_id not in held:
                held.add(project_id)
                pending.append(row)

        def project_rows(value):
            return value.get("projects", [])

        def owner_ids(value):
            return {
                item.get("runtime_id")
                for item in project_rows(value)
                if item.get("runtime_id")
            }

        def verified_target(project, target_id, expected_fence):
            if (
                project is None
                or project.get("phase") != "verified"
                or project.get("target_version") != version
                or project.get("fencing_token", 0) <= expected_fence
            ):
                return False
            return (
                project.get("runtime_id") == target_id
                and project.get("runtime_version") == version
            ) or (
                project.get("runtime_id") is None
                and project.get("runtime_version") is None
            )

        def verified_successor(value, project, source_id, target_id, source_fence):
            # A clean shutdown may replace a fully transferred target before the
            # deployer finishes its journal. Never rewrite that transfer's IDs.
            # The saved source-retirement receipt proves this deployer already
            # observed verified ownership by the original target.
            steps = list(journal.get("steps", {}).values())
            handoff = next(
                (
                    step
                    for step in steps
                    if step.get("action") == "handoff"
                    and step.get("parameters")
                    == {
                        "project_id": project["project_id"],
                        "target_runtime_id": target_id,
                    }
                    and step.get("receipt", {}).get("state") == "succeeded"
                ),
                None,
            )
            retirement = next(
                (
                    step
                    for step in steps
                    if step.get("action") == "retire"
                    and step.get("parameters") == {"runtime_id": source_id}
                    and step.get("receipt", {}).get("state") == "succeeded"
                    and (step["receipt"].get("result") or {}).get("runtime_id")
                    == source_id
                ),
                None,
            )
            processes = value.get("processes")
            successor_id = project.get("runtime_id")
            if (
                handoff is None
                or retirement is None
                or not isinstance(processes, list)
                or not successor_id
                or source_id in owner_ids(value)
                or target_id in owner_ids(value)
                or any(
                    row.get("runtime_id") in (source_id, target_id) for row in processes
                )
                or value.get("target_execution_version") != version
                or project.get("phase") != "verified"
                or project.get("runtime_version") != version
                or project.get("target_version") != version
                or project.get("admission_held") is not False
                or project.get("blockers") != []
            ):
                return False
            # Core grants transfer ownership at source_fence + 1. A later
            # claimant must exceed that grant, even when the handoff response
            # predates verification and therefore has no saved target fence.
            target_fence = source_fence + 1
            for row in (handoff["receipt"].get("result") or {}).get("projects", []):
                if (
                    row.get("project_id") == project["project_id"]
                    and row.get("runtime_id") == target_id
                    and row.get("phase") == "verified"
                ):
                    target_fence = max(target_fence, row.get("fencing_token", 0))
            if project.get("fencing_token", 0) <= target_fence:
                return False
            if not any(
                row.get("runtime_id") == successor_id
                and row.get("role") == "execution"
                and row.get("version") == version
                and row.get("state") == "ready"
                and row.get("ready_verified") is True
                for row in processes
            ):
                return False
            journal.setdefault("reconciled_successors", {})[project["project_id"]] = {
                "runtime_id": successor_id,
                "original_target_runtime_id": target_id,
                "source_runtime_id": source_id,
                "fencing_token": project["fencing_token"],
                "original_target_fence_lower_bound": target_fence,
                "deployment_revision": value.get("revision"),
                "handoff_operation_id": handoff.get("operation_id"),
                "source_retirement_operation_id": retirement.get("operation_id"),
            }
            self.save(self.record)
            return True

        def step_key(project_id):
            # A project re-journaled after recovery onto an older version
            # starts a new generation: saved operation IDs are never reused.
            key = hashlib.sha256(project_id.encode()).hexdigest()
            generation = journal.get("handoff_generation", {}).get(project_id, 0)
            return key if not generation else f"{key}:g{generation}"

        def verified_recovery(value, project, source_id, source_fence):
            """Accept Core's own verified recovery past the journaled source.

            When a handoff stalls and its source worker stops, expired-owner
            recovery grants the project to a fresh worker this deployer never
            prepared. Core reports the recovery that granted the current owner;
            it is proof only if it started at or after the exact source grant
            this deployment journaled and has fully verified its restoration.
            """
            recovery = project.get("recovery")
            processes = value.get("processes")
            successor_id = project.get("runtime_id")
            if (
                not isinstance(recovery, dict)
                or not isinstance(processes, list)
                or not successor_id
                or recovery.get("phase") != "verified"
                or recovery.get("target_runtime_id") != successor_id
                or recovery.get("target_fencing_token") != project.get("fencing_token")
                or not isinstance(recovery.get("source_fencing_token"), int)
                or recovery["source_fencing_token"] < source_fence
                or (
                    recovery["source_fencing_token"] == source_fence
                    and recovery.get("source_runtime_id") != source_id
                )
                or project.get("fencing_token", 0) <= source_fence
                or source_id in owner_ids(value)
                or project.get("phase") != "verified"
                or project.get("admission_held") is not False
                or project.get("blockers") != []
            ):
                return False
            if not any(
                row.get("runtime_id") == successor_id
                and row.get("role") == "execution"
                and row.get("version") == project.get("runtime_version")
                and row.get("state") == "ready"
                and row.get("ready_verified") is True
                for row in processes
            ):
                return False
            journal.setdefault("reconciled_recoveries", {})[project["project_id"]] = {
                "runtime_id": successor_id,
                "runtime_version": project.get("runtime_version"),
                "fencing_token": project["fencing_token"],
                "source_runtime_id": source_id,
                "source_fencing_token": source_fence,
                "recovery_operation_id": recovery.get("operation_id"),
                "recovery_source_runtime_id": recovery.get("source_runtime_id"),
                "recovery_source_fencing_token": recovery["source_fencing_token"],
                "deployment_revision": value.get("revision"),
            }
            self.save(self.record)
            return True

        def only_structural_blockers(project):
            """Whether every blocker is one that never drains by itself.

            Waiting out the grace for these only delays the stop. A blocker
            that can drain (a turn finishing, a terminal, an approval) keeps
            the full grace. Unrestorable records count only once they have
            stayed unchanged for STRUCTURAL_SETTLE_SECONDS, so a running
            turn's short tool calls still get to finish.
            """
            project_id = project["project_id"]
            blockers = [
                item
                for item in project.get("blockers") or []
                if not (isinstance(item, str) and INVENTORY_RETRY.fullmatch(item))
            ]
            seen = journal.setdefault("unrestorable_blockers_seen", {})
            if not blockers or not all(isinstance(item, str) for item in blockers):
                seen.pop(project_id, None)
                return False
            if all(
                any(pattern.fullmatch(item) for pattern in STRUCTURAL_BLOCKERS)
                for item in blockers
            ):
                return True
            if not all(
                UNRESTORABLE_RECORD.fullmatch(item)
                or any(pattern.fullmatch(item) for pattern in STRUCTURAL_BLOCKERS)
                for item in blockers
            ):
                seen.pop(project_id, None)
                return False
            signature = sorted(blockers)
            first = seen.get(project_id)
            if not isinstance(first, dict) or first.get("blockers") != signature:
                seen[project_id] = {"blockers": signature, "since": self.clock()}
                self.save(self.record)
                return False
            return self.clock() - first["since"] >= STRUCTURAL_SETTLE_SECONDS

        def evict_overdue(value, project):
            """Stop a journaled source that has not handed off within grace."""
            project_id = project["project_id"]
            source_id = source_by_project.get(project_id)
            fence = source_fence_by_project.get(project_id)
            if (
                self.handoff_grace_seconds is None
                or source_id is None
                or fence is None
                or project.get("runtime_id") != source_id
                or project.get("fencing_token") != fence
                or project.get("runtime_version") == version
            ):
                return False
            started = journal.setdefault("handoff_started_at", {})
            if project_id not in started:
                started[project_id] = self.clock()
                self.save(self.record)
            if (
                self.clock() - started[project_id] < self.handoff_grace_seconds
                and not only_structural_blockers(project)
            ):
                return False
            owner = {
                "project_id": project_id,
                "runtime_id": source_id,
                "fencing_token": fence,
            }

            def moved(fresh):
                row = next(
                    (
                        item
                        for item in project_rows(fresh)
                        if item.get("project_id") == project_id
                    ),
                    None,
                )
                if row is None or (row.get("runtime_id"), row.get("fencing_token")) == (
                    source_id,
                    fence,
                ):
                    return None
                return {**owner, "observed_owner": row.get("runtime_id")}

            result = self._operation(
                journal,
                "evict/" + step_key(project_id),
                "evict_execution",
                {"expected_owner": owner},
                effect=moved,
            )
            journal.setdefault("evicted_sources", {})[project_id] = {
                **owner,
                "blockers": project.get("blockers", []),
                "phase": project.get("phase"),
                "affected_project_ids": result.get("affected_project_ids"),
            }
            self.save(self.record)
            return True

        def waiting(value, pending, pinned_rows):
            self.record["active"] = version
            journal["waiting_for_handoffs"] = {
                "pending": pending,
                "pinned": pinned_rows,
            }
            self.save(self.record)
            return {
                "status": "waiting_for_handoffs",
                "commit": version,
                "pending": pending,
                "pinned": pinned_rows,
                "deployment": value,
            }

        def retire_ownerless(runtime_id, value):
            if runtime_id in owner_ids(value):
                return None, value
            key = hashlib.sha256(runtime_id.encode()).hexdigest()
            result = self._operation(
                journal,
                "retire/" + key,
                "retire",
                {"runtime_id": runtime_id},
                effect=self._retired(runtime_id),
            )
            if result.get("runtime_id") != runtime_id:
                raise RuntimeError("Retirement receipt named a different runtime")
            fresh = self._status()
            if runtime_id in owner_ids(fresh):
                raise RuntimeError(
                    "The retired runtime still owns a project in fresh deployment status"
                )
            return result, fresh

        # Resolve transfers that completed before an interrupted deployer turn,
        # or in an earlier pass of this one. A verified owner transfer is the
        # only point at which its exact old runtime can be retired safely.
        resolved: dict | None = status
        for project_id, source_id in list(source_by_project.items()):
            status = resolved if resolved is not None else self._status()
            resolved = status
            project = next(
                (
                    row
                    for row in project_rows(status)
                    if row.get("project_id") == project_id
                ),
                None,
            )
            target_id = target_by_project.get(project_id)
            # Without a prepared target only a recovery can have moved it.
            if project is None or (
                target_id is None
                and project.get("runtime_id") in (source_by_project[project_id], None)
            ):
                continue
            expected_fence = source_fence_by_project.get(project_id)
            if expected_fence is None:
                return waiting(
                    status,
                    [
                        {
                            "project_id": project_id,
                            "detail": "Missing journaled source fence",
                        }
                    ],
                    pinned,
                )
            source_id = source_by_project[project_id]
            if project.get("runtime_id") == source_id:
                continue
            if project.get("runtime_id") not in (
                target_id,
                None,
            ) and verified_recovery(status, project, source_id, expected_fence):
                # Core recovered the project itself. Retire what this
                # deployment left without work: the old source and the target
                # it prepared, which never received the project.
                resolved = None
                try:
                    for leftover in (source_id, target_id):
                        if leftover and any(
                            row.get("runtime_id") == leftover
                            for row in status.get("processes") or []
                        ):
                            _, status = retire_ownerless(leftover, status)
                except (RuntimeError, OSError) as error:
                    return waiting(
                        status,
                        [
                            *pending,
                            {"project_id": project_id, "detail": str(error)[:1000]},
                        ],
                        pinned,
                    )
                if project.get("runtime_version") != version:
                    # Recovered onto an older version: hand the project off
                    # again from its new owner, under a new generation.
                    generations = journal.setdefault("handoff_generation", {})
                    generations[project_id] = generations.get(project_id, 0) + 1
                    # A new owner gets its own grace period.
                    journal.setdefault("handoff_started_at", {})[project_id] = (
                        self.clock()
                    )
                    source_by_project[project_id] = project["runtime_id"]
                    source_fence_by_project[project_id] = project["fencing_token"]
                    if project["runtime_id"] not in sources:
                        sources.append(project["runtime_id"])
                    target_by_project.pop(project_id, None)
                    self.save(self.record)
                continue
            successor_verified = False
            if project.get("runtime_id") not in (target_id, None):
                # A previously attempted retirement may have completed through
                # coordinated host shutdown. Refresh only its immutable Core
                # receipt before requiring that proof for the successor. This
                # path never dispatches retirement or allocates another ID.
                for step in journal["steps"].values():
                    if (
                        step.get("action") == "retire"
                        and step.get("parameters") == {"runtime_id": source_id}
                        and step.get("receipt", {}).get("state")
                        in {"running", "uncertain"}
                    ):
                        resolved = None
                        try:
                            operation_id = step["operation_id"]
                            receipt = self.get("deployment/operations/" + operation_id)
                            if (
                                receipt.get("state") == "uncertain"
                                and self.reconcile_operation is not None
                            ):
                                receipt = self.reconcile_operation(operation_id)
                            if receipt.get("operation_id") != operation_id:
                                raise RuntimeError(
                                    "Retirement readback named another operation"
                                )
                            step["receipt"] = receipt
                            self.save(self.record)
                        except (RuntimeError, OSError) as error:
                            return waiting(
                                status,
                                [
                                    *pending,
                                    {
                                        "project_id": project_id,
                                        "detail": str(error)[:1000],
                                    },
                                ],
                                pinned,
                            )
                successor_verified = verified_successor(
                    status, project, source_id, target_id, expected_fence
                )
            if (
                project.get("runtime_id") not in (target_id, None)
                and not successor_verified
            ):
                if isinstance(project.get("recovery"), dict):
                    # A grace-period stop: Core restores the project while the
                    # others keep moving.
                    hold(
                        project_id,
                        {
                            **project,
                            "detail": "Core is recovering the project onto a new worker",
                        },
                        counts=False,
                    )
                    continue
                # An owner this deployment cannot explain stops every move
                # until it is reconciled.
                return waiting(
                    status,
                    [
                        *pending,
                        {
                            **project,
                            "detail": "Project owner changed during handoff reconciliation",
                        },
                    ],
                    pinned,
                )
            if not successor_verified and not verified_target(
                project, target_id, expected_fence
            ):
                hold(
                    project_id,
                    {
                        **project,
                        "detail": "Target ownership is not yet durably verified; source retained",
                    },
                )
                continue
            if source_id not in owner_ids(status):
                listed = status.get("processes")
                if isinstance(listed, list) and not any(
                    isinstance(row, dict) and row.get("runtime_id") == source_id
                    for row in listed
                ) and not self._retirement_uncertain(journal, source_id):
                    # Core already ended the source: an evicted source whose
                    # project Core recovered onto this deployment's own
                    # prepared target. Nothing is left to retire.
                    continue
                resolved = None
                try:
                    _, status = retire_ownerless(source_id, status)
                except (RuntimeError, OSError) as error:
                    return waiting(
                        status,
                        [
                            *pending,
                            {"runtime_id": source_id, "detail": str(error)[:1000]},
                        ],
                        pinned,
                    )
            else:
                # A handed-off source should own nothing else; stop every move
                # until that is reconciled.
                return waiting(
                    status,
                    [
                        *pending,
                        {
                            "project_id": project_id,
                            "runtime_id": source_id,
                            "detail": "Source still owns another project; retain it and reconcile before preparing another target",
                        },
                    ],
                    pinned,
                )

        # Move up to handoff_concurrency projects at a time. A project's target
        # is prepared and its handoff requested while others still drain; each
        # source is retired only once fresh status shows it ownerless. Projects
        # past the limit wait for a later pass. A pass that only skips projects
        # changes nothing, so it reuses one status read: deployment status
        # lists every project, and reading it once per project made a pass over
        # a thousand projects take minutes.
        fresh: dict | None = resolved
        queued: list[dict] = []
        for original in projects:
            project_id = original.get("project_id")
            if not project_id:
                continue
            status = fresh if fresh is not None else self._status()
            fresh = status
            project = next(
                (
                    row
                    for row in project_rows(status)
                    if row.get("project_id") == project_id
                ),
                None,
            )
            if project is None or not project.get("runtime_id"):
                continue
            if project_id in held:
                continue
            try:
                evicted = evict_overdue(status, project)
            except (RuntimeError, OSError) as error:
                return waiting(
                    status,
                    [*pending, {"project_id": project_id, "detail": str(error)[:1000]}],
                    pinned,
                )
            if evicted:
                fresh = None
                hold(
                    project_id,
                    {
                        "project_id": project_id,
                        "detail": "The source did not hand off within its grace period and was stopped; waiting for Core to recover the project",
                    },
                    counts=False,
                )
                continue
            if project.get("runtime_version") == version:
                if project.get("phase") not in (None, "verified"):
                    hold(
                        project_id,
                        {
                            **project,
                            "detail": "Target handoff is still in progress; source retained",
                        },
                    )
                continue

            if (
                self.handoff_grace_seconds is None
                and project.get("blockers")
                and not project.get("admission_held", True)
            ):
                pinned.append(project)
                continue
            # Another in-flight handoff owns the project's transition. Do not
            # prepare a competing target or change its immutable operation.
            if project.get("phase") not in (None, "verified"):
                if target_by_project.get(project_id):
                    # This deployment's own handoff, still draining admitted
                    # work on the source. The other projects keep moving.
                    hold(
                        project_id,
                        {
                            **project,
                            "detail": "The source is finishing admitted work before handoff",
                        },
                    )
                    continue
                return waiting(
                    status,
                    [
                        *pending,
                        {
                            **project,
                            "detail": "A different or unfinished handoff must be reconciled first",
                        },
                    ],
                    pinned,
                )

            source_id = project["runtime_id"]
            source_projects = [
                row
                for row in project_rows(status)
                if row.get("runtime_id") == source_id
            ]
            if len(source_projects) > 1:
                if (
                    self.handoff_grace_seconds is not None
                    and project_id not in source_by_project
                ):
                    # One handoff cannot retire a shared source. Journal it
                    # so that, after the grace period, stopping the source
                    # lets Core recover all of its projects onto the target.
                    source_by_project[project_id] = source_id
                    source_fence_by_project[project_id] = project.get(
                        "fencing_token", 0
                    )
                    journal.setdefault("handoff_started_at", {})[project_id] = (
                        self.clock()
                    )
                    if source_id not in sources:
                        sources.append(source_id)
                    self.save(self.record)
                pinned.append(
                    {
                        **project,
                        "deployment_blocker": "Source runtime serves multiple projects and cannot be retired after one handoff",
                    }
                )
                continue
            if len(in_flight) >= self.handoff_concurrency:
                queued.append(
                    {
                        "project_id": project_id,
                        "runtime_id": source_id,
                        "detail": f"Queued behind {len(in_flight)} in-flight handoff(s)",
                    }
                )
                continue
            # From here this iteration acts on Core; the next one reads it again.
            fresh = None
            in_flight.add(project_id)
            saved_source = source_by_project.get(project_id)
            if saved_source and saved_source != source_id:
                return waiting(
                    status,
                    [
                        *pending,
                        {
                            **project,
                            "detail": "Project owner changed since this deployment journaled its source",
                        },
                    ],
                    pinned,
                )
            if not saved_source:
                source_by_project[project_id] = source_id
                source_fence_by_project[project_id] = project.get("fencing_token", 0)
                journal.setdefault("handoff_started_at", {})[project_id] = self.clock()
                if source_id not in sources:
                    sources.append(source_id)
                self.save(self.record)

            project_key = step_key(project_id)
            target_id = target_by_project.get(project_id)
            handed_off = None
            try:
                if target_id is None:
                    worker = self._operation(
                        journal,
                        "worker/" + project_key,
                        "prepare_execution",
                        {"version": version},
                        absent=lambda value: self._no_unowned_worker(
                            value, version, set(target_by_project.values())
                        ),
                    )
                    target_id = worker.get("runtime_id")
                    if not target_id:
                        raise RuntimeError("Prepared execution omitted its runtime ID")
                    target_by_project[project_id] = target_id
                    self.save(self.record)
                fence = source_fence_by_project[project_id]
                handed_off = self._operation(
                    journal,
                    "handoff/" + project_key,
                    "handoff",
                    {"project_id": project_id, "target_runtime_id": target_id},
                    effect=lambda value: (
                        {"project_id": project_id, "runtime_id": target_id}
                        if verified_target(
                            next(
                                (
                                    row
                                    for row in project_rows(value)
                                    if row.get("project_id") == project_id
                                ),
                                None,
                            ),
                            target_id,
                            fence,
                        )
                        else None
                    ),
                    absent=lambda value: self._handoff_absent(
                        value, project_id, source_id, fence, version
                    ),
                )
            except (RuntimeError, OSError) as error:
                step = journal["steps"].get("handoff/" + project_key, {})
                receipt = step.get("receipt", {})
                status = self._status()
                current = next(
                    (
                        row
                        for row in project_rows(status)
                        if row.get("project_id") == project_id
                    ),
                    None,
                )
                expected_fence = source_fence_by_project[project_id]
                if target_id and verified_target(current, target_id, expected_fence):
                    assert current is not None
                    journal.setdefault("reconciled_handoffs", {})[project_id] = {
                        "operation_id": step.get("operation_id"),
                        "runtime_id": target_id,
                        "fencing_token": current["fencing_token"],
                        "source_runtime_id": source_id,
                    }
                    self.save(self.record)
                else:
                    if receipt.get("state") != "failed":
                        hold(
                            project_id,
                            {"project_id": project_id, "detail": str(error)[:1000]},
                        )
                        continue

                    # A definite failed operation leaves no transferred owner.
                    # A prepared target is retired only after fresh status proves
                    # no project owns it; otherwise preserve it and stop.
                    if target_id and target_id not in owner_ids(status):
                        target_key = hashlib.sha256(target_id.encode()).hexdigest()
                        try:
                            retired = self._operation(
                                journal,
                                "retire-unused-target/" + target_key,
                                "retire",
                                {"runtime_id": target_id},
                                effect=self._retired(target_id),
                            )
                            if retired.get("runtime_id") != target_id:
                                raise RuntimeError(
                                    "Unused-target retirement named a different runtime"
                                )
                            status = self._status()
                            if target_id in owner_ids(status):
                                raise RuntimeError(
                                    "Unused target acquired a project before retirement was verified"
                                )
                        except (RuntimeError, OSError) as retire_error:
                            return waiting(
                                status,
                                [
                                    *pending,
                                    {
                                        "project_id": project_id,
                                        "runtime_id": target_id,
                                        "detail": str(retire_error)[:1000],
                                    },
                                ],
                                pinned,
                            )
                        # The refused handoff is asked again on a later run,
                        # with a newly prepared target in place of the retired one.
                        target_by_project.pop(project_id, None)
                        worker_step = journal["steps"].get("worker/" + project_key)
                        if isinstance(worker_step, dict):
                            self._attempt(
                                journal,
                                "worker/" + project_key,
                                "prepare_execution",
                                {"version": version},
                                worker_step,
                            )
                        self.save(self.record)
                    in_flight.discard(project_id)
                    pinned.append({**project, "deployment_blocker": str(error)[:1000]})
                    continue

            # Core's handoff receipt carries the project's row as read right
            # after the request committed. A transfer that is not verified
            # there (the source still drains admitted work) is only held
            # until a later pass, so it needs no full status read now: that
            # read lists every project and cost seconds per handoff.
            summary = (
                handed_off.get("project") if isinstance(handed_off, dict) else None
            )
            if (
                isinstance(summary, dict)
                and summary.get("project_id") == project_id
                and not verified_target(
                    summary, target_id, source_fence_by_project[project_id]
                )
            ):
                hold(
                    project_id,
                    {
                        **summary,
                        "detail": "Waiting for verified target ownership and a newer fencing token",
                    },
                )
                continue

            status = self._status()
            transferred = next(
                (
                    row
                    for row in project_rows(status)
                    if row.get("project_id") == project_id
                ),
                None,
            )
            expected_fence = source_fence_by_project[project_id]
            if not verified_target(transferred, target_id, expected_fence):
                hold(
                    project_id,
                    {
                        **(transferred or {"project_id": project_id}),
                        "detail": "Waiting for verified target ownership and a newer fencing token",
                    },
                )
                continue

            if source_id in owner_ids(status):
                hold(
                    project_id,
                    {
                        "project_id": project_id,
                        "runtime_id": source_id,
                        "detail": "Source runtime still owns a project; retained until it is ownerless",
                    },
                )
                continue
            try:
                _, status = retire_ownerless(source_id, status)
            except (RuntimeError, OSError) as error:
                hold(
                    project_id,
                    {
                        "project_id": project_id,
                        "runtime_id": source_id,
                        "detail": str(error)[:1000],
                    },
                )
                continue
            in_flight.discard(project_id)

        if pending or queued:
            # Every waiting project is reported together; a later pass moves
            # each one on without waiting for the others.
            return waiting(fresh or self._status(), [*pending, *queued], pinned)

        # A rollback that replaced an unfinished promotion retires what that
        # promotion left without work: the sources of transfers that moved
        # past them, and targets that never received their project.
        superseded = journal.get("superseded")
        status = self._status()
        for runtime_id in self._superseded_leftovers(
            superseded,
            status,
            {*source_by_project.values(), *target_by_project.values()},
        ):
            try:
                _, status = retire_ownerless(runtime_id, status)
            except (RuntimeError, OSError) as error:
                return waiting(
                    status,
                    [{"runtime_id": runtime_id, "detail": str(error)[:1000]}],
                    pinned,
                )

        status = self._status()
        remaining = [
            project
            for project in project_rows(status)
            if project.get("runtime_id") and project.get("runtime_version") != version
        ]
        self.record["active"] = version
        if remaining or pinned:
            return waiting(status, remaining, pinned)

        # Every project now runs the target. An unowned execution worker of
        # another version serves nothing, but it stays resident and would hold
        # the next release at "execution staged"; retire it now.
        for runtime_id in self._unowned_old_workers(status, version):
            try:
                _, status = retire_ownerless(runtime_id, status)
            except (RuntimeError, OSError) as error:
                return waiting(
                    status,
                    [{"runtime_id": runtime_id, "detail": str(error)[:1000]}],
                    pinned,
                )

        journal["state"] = "complete"
        journal.pop("waiting_for_handoffs", None)
        self.record.update(
            previous=journal.get("previous"), pending=None, promoting=None
        )
        self.save(self.record)
        return {
            "status": "promoted",
            "commit": version,
        }
