"""Staged deployment retries preserve continuing data and bound resident versions."""

import copy
import importlib.util
from pathlib import Path
from urllib.error import HTTPError

import pytest
from pydantic import TypeAdapter
from nebula.v3.runtime_management import Identifier

SOURCE = (
    Path(__file__).resolve().parents[1] / "scripts/simulation/nebula_staged_deployer.py"
)
SPEC = importlib.util.spec_from_file_location("staged_deployer", SOURCE)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class Host:
    def __init__(self):
        self.state = {
            "protocol": "nebula.runtime/v1",
            "revision": 1,
            "api_version": "v1",
            "resident_versions": ["v1"],
            "projects": [
                {
                    "project_id": "project",
                    "runtime_id": "old",
                    "runtime_version": "v1",
                    "fencing_token": 1,
                    "phase": None,
                }
            ],
        }
        self.receipts, self.calls, self.saved = {}, [], []
        self.live_runtimes = {"old": "v1"}
        self.worker_versions = {}
        self.lose_promotion = False
        self.lose_handoff = False
        self.hold_unverified = False
        self.auto_retire_no_chat = False
        self.pinned = False
        self.migration_fails = False
        self.data = {"continuing": "keep"}

    def get(self, path):
        assert path == "deployment/status"
        if not self.hold_unverified:
            changed = False
            for project in self.state["projects"]:
                if project.get("phase") == "transferred":
                    project["phase"] = "verified"
                    changed = True
                runtime_id = project.get("runtime_id")
                if (
                    self.auto_retire_no_chat
                    and project.get("phase") == "verified"
                    and runtime_id in self.worker_versions
                ):
                    self.live_runtimes.pop(runtime_id, None)
                    project["runtime_id"] = None
                    project["runtime_version"] = None
                    changed = True
            if changed:
                self.state["revision"] += 1
                self._refresh_resident_versions()
        return copy.deepcopy(self.state)

    def post(self, path, request):
        assert path == "deployment/operations"
        TypeAdapter(Identifier).validate_python(request["operation_id"])
        key, action, values = (
            request["operation_id"],
            request["action"],
            request["parameters"],
        )
        if key in self.receipts:
            return self.receipts[key]
        self.calls.append((action, values.copy()))
        result = {}
        if action == "migrate" and self.migration_fails:
            return {
                "operation_id": key,
                "state": "failed",
                "result": {"detail": "incompatible migration"},
            }
        if action in {"prepare_api", "prepare_execution"}:
            if action == "prepare_api":
                result["runtime_id"] = "worker-api-" + values["version"]
            else:
                result["runtime_id"] = (
                    "worker-" + values["version"] + "-" + str(len(self.worker_versions))
                )
                self.worker_versions[result["runtime_id"]] = values["version"]
                self.live_runtimes[result["runtime_id"]] = values["version"]
                self._refresh_resident_versions()
        if action == "promote_api":
            self.state["api_version"] = values["runtime_id"].removeprefix("worker-api-")
        if action in {"target_execution", "rollback_code"}:
            resident = self.state["resident_versions"]
            if values["version"] not in resident and len(resident) >= 2:
                # Core refuses a target no worker could start as.
                receipt = {
                    "operation_id": key,
                    "action": action,
                    "state": "failed",
                    "result": {
                        "detail": "Release "
                        + values["version"]
                        + " cannot become the execution target"
                    },
                }
                self.receipts[key] = receipt
                return receipt
            self.state["target_execution_version"] = values["version"]
        if action == "handoff":
            project = next(
                item
                for item in self.state["projects"]
                if item["project_id"] == values["project_id"]
            )
            if self.pinned:
                project.update(
                    blockers=["An open terminal needs this runtime"],
                    admission_held=False,
                )
                receipt = {
                    "operation_id": key,
                    "action": action,
                    "state": "failed",
                    "result": {"detail": "An open terminal needs this runtime"},
                }
                self.receipts[key] = receipt
                return receipt
            else:
                version = self.worker_versions[values["target_runtime_id"]]
                phase = "transferred" if self.lose_handoff else "verified"
                project.update(
                    runtime_id=values["target_runtime_id"],
                    runtime_version=version,
                    target_version=version,
                    phase=phase,
                    fencing_token=project.get("fencing_token", 0) + 1,
                )
        if action == "retire":
            self.live_runtimes.pop(values["runtime_id"], None)
            self._refresh_resident_versions()
            result["runtime_id"] = values["runtime_id"]
        self.state["revision"] += 1
        receipt = {
            "operation_id": key,
            "action": action,
            "state": "succeeded",
            "result": result,
        }
        self.receipts[key] = receipt
        if action == "handoff" and self.lose_handoff:
            self.lose_handoff = False
            raise OSError("lost reply after committed handoff")
        if action == "promote_api" and self.lose_promotion:
            self.lose_promotion = False
            raise OSError("lost reply after committed promotion")
        return receipt

    def _refresh_resident_versions(self):
        self.state["resident_versions"] = sorted(set(self.live_runtimes.values()))

    def deployer(self, record):
        return module.StagedDeployer(
            record,
            get=self.get,
            post=self.post,
            save=lambda value: self.saved.append(copy.deepcopy(value)),
            verify=lambda version: (Path("/retained") / version, "a" * 64),
        )

    def deployer_with_activation(self, record, activate_host):
        return module.StagedDeployer(
            record,
            get=self.get,
            post=self.post,
            save=lambda value: self.saved.append(copy.deepcopy(value)),
            verify=lambda version: (Path("/retained") / version, "a" * 64),
            activate_host=activate_host,
        )


def test_promotion_moves_project_without_touching_continuing_data():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    result = host.deployer(record).promote("v2")
    assert result["status"] == "promoted"
    assert host.state["projects"][0]["runtime_version"] == "v2"
    assert host.state["projects"][0]["phase"] == "verified"
    assert host.state["projects"][0]["fencing_token"] == 2
    assert "old" not in host.live_runtimes
    assert host.data == {"continuing": "keep"}
    assert record["previous"] == "v1" and record["pending"] is None


def test_verified_no_chat_target_can_be_retired_before_source_release():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.auto_retire_no_chat = True
    result = host.deployer(record).promote("v2")
    actions = [action for action, _ in host.calls]
    assert result["status"] == "promoted"
    assert host.state["projects"][0]["runtime_id"] is None
    assert "old" not in host.live_runtimes
    assert actions.index("handoff") < actions.index("retire", actions.index("handoff"))


def test_host_activation_runs_after_migration_and_before_api_promotion():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    events = []

    def activate_host(version):
        events.append("activate_host")
        return {
            "operation_id": record["runtime_deployment"]["host_activation"][
                "operation_id"
            ],
            "status": "host_activated",
            "version": version,
            "health_commit": version,
        }

    def post(path, request):
        events.append(request["action"])
        return host.post(path, request)

    deployer = host.deployer_with_activation(record, activate_host)
    deployer.post = post
    deployer.promote("v2")
    assert events.index("migrate") < events.index("activate_host")
    assert events.index("activate_host") < events.index("prepare_api")
    assert record["runtime_deployment"]["host_activation"]["result"]["version"] == "v2"


def test_projects_move_serially_and_retire_each_source_before_next_target():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.state["projects"].append(
        {
            "project_id": "project-2",
            "runtime_id": "old-2",
            "runtime_version": "v1",
            "fencing_token": 1,
            "phase": None,
        }
    )
    host.live_runtimes["old-2"] = "v1"
    result = host.deployer(record).promote("v2")
    actions = [action for action, _ in host.calls]
    first_prepare = actions.index("prepare_execution")
    first_retire = actions.index("retire")
    second_prepare = actions.index("prepare_execution", first_prepare + 1)
    assert result["status"] == "promoted"
    assert first_prepare < first_retire < second_prepare
    assert "old" not in host.live_runtimes and "old-2" not in host.live_runtimes


def test_shared_source_stops_before_preparing_another_target():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.state["projects"].append(
        {
            "project_id": "project-2",
            "runtime_id": "old",
            "runtime_version": "v1",
            "fencing_token": 1,
            "phase": None,
        }
    )
    result = host.deployer(record).promote("v2")
    actions = [action for action, _ in host.calls]
    assert result["status"] == "waiting_for_handoffs"
    assert actions.count("prepare_execution") == 0
    assert "retire" not in actions


def test_lost_promotion_reply_reuses_the_exact_operation():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.lose_promotion = True
    with pytest.raises(OSError):
        host.deployer(record).promote("v2")
    journal_id = record["runtime_deployment"]["id"]
    assert host.deployer(record).promote("v2")["status"] == "promoted"
    assert [action for action, _ in host.calls].count("promote_api") == 1
    assert record["runtime_deployment"]["id"] == journal_id


def test_lost_handoff_reply_reconciles_before_retiring_or_advancing():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.state["projects"].append(
        {
            "project_id": "project-2",
            "runtime_id": "old-2",
            "runtime_version": "v1",
            "fencing_token": 1,
            "phase": None,
        }
    )
    host.live_runtimes["old-2"] = "v1"
    host.lose_handoff = True
    host.hold_unverified = True
    result = host.deployer(record).promote("v2")
    actions = [action for action, _ in host.calls]
    assert result["status"] == "waiting_for_handoffs"
    assert actions.count("prepare_execution") == 1
    assert "retire" not in actions
    host.hold_unverified = False
    assert host.deployer(record).promote("v2")["status"] == "promoted"
    actions = [action for action, _ in host.calls]
    handoffs = [
        parameters["project_id"]
        for action, parameters in host.calls
        if action == "handoff"
    ]
    assert sorted(handoffs) == ["project", "project-2"]
    first_prepare = actions.index("prepare_execution")
    second_prepare = actions.index("prepare_execution", first_prepare + 1)
    assert actions.index("retire") < second_prepare


def test_third_execution_version_stays_staged():
    host, record = Host(), {"active": "v2", "pending": "v3"}
    host.state["resident_versions"] = ["v1", "v2"]
    host.state["target_execution_version"] = "v2"
    assert (
        host.deployer(record).promote("v3")["status"] == "api_promoted_execution_staged"
    )
    actions = [action for action, _ in host.calls]
    assert "promote_api" in actions and host.state["api_version"] == "v3"
    assert "target_execution" not in actions
    assert "prepare_execution" not in actions and "handoff" not in actions
    assert host.state["target_execution_version"] == "v2"
    assert record["pending"] == "v3"
    assert "target" not in record["runtime_deployment"]["steps"]


def test_staged_execution_names_the_projects_pinning_each_version():
    host, record = Host(), {"active": "v2", "pending": "v3"}
    host.state["projects"].append(
        {
            "project_id": "apple",
            "runtime_id": "current",
            "runtime_version": "v2",
            "fencing_token": 1,
            "phase": "finishing",
            "blockers": [],
        }
    )
    host.live_runtimes["current"] = "v2"
    host._refresh_resident_versions()
    host.state["processes"] = [
        {"runtime_id": "old", "version": "v1", "role": "execution"},
        {"runtime_id": "current", "version": "v2", "role": "execution"},
        {"runtime_id": "spare", "version": "v2", "role": "execution"},
    ]

    result = host.deployer(record).promote("v3")

    assert result["status"] == "api_promoted_execution_staged"
    assert "versions v1, v2 are resident" in result["detail"]
    assert "version v1 is kept by project" in result["detail"]
    assert (
        "version v2 is kept by apple (handoff finishing) and unowned worker(s) spare"
        in result["detail"]
    )
    assert "then rerun this deployment" in result["detail"]
    assert result["blockers"] == [
        {
            "version": "v1",
            "projects": [
                {
                    "project_id": "project",
                    "runtime_id": "old",
                    "phase": None,
                    "blockers": [],
                }
            ],
            "unowned_runtime_ids": [],
        },
        {
            "version": "v2",
            "projects": [
                {
                    "project_id": "apple",
                    "runtime_id": "current",
                    "phase": "finishing",
                    "blockers": [],
                }
            ],
            "unowned_runtime_ids": ["spare"],
        },
    ]


def test_staged_promotion_resumes_once_an_older_version_retires():
    host, record = Host(), {"active": "v2", "pending": "v3"}
    host.state["projects"].append(
        {
            "project_id": "project-2",
            "runtime_id": "current",
            "runtime_version": "v2",
            "fencing_token": 1,
            "phase": None,
        }
    )
    host.live_runtimes["current"] = "v2"
    host._refresh_resident_versions()
    first = host.deployer(record).promote("v3")
    assert first["status"] == "api_promoted_execution_staged"
    journal_id = record["runtime_deployment"]["id"]

    # The v1 project goes idle and its worker retires, freeing a slot.
    host.live_runtimes.pop("old")
    host.state["projects"][0].update(runtime_id=None, runtime_version=None)
    host._refresh_resident_versions()
    assert host.deployer(record).promote("v3")["status"] == "promoted"
    actions = [action for action, _ in host.calls]
    assert actions.count("promote_api") == 1
    assert actions.count("target_execution") == 1
    assert host.state["target_execution_version"] == "v3"
    assert host.state["projects"][1]["runtime_version"] == "v3"
    assert record["runtime_deployment"]["id"] == journal_id


def test_code_rollback_to_a_third_version_keeps_the_target():
    host, record = Host(), {"active": "v3", "previous": "v1"}
    host.live_runtimes = {"old": "v2", "new": "v3"}
    host._refresh_resident_versions()
    host.state["api_version"] = "v3"
    host.state["target_execution_version"] = "v3"
    result = host.deployer(record).rollback("v1")
    assert result["status"] == "api_promoted_execution_staged"
    actions = [action for action, _ in host.calls]
    assert "rollback_code" not in actions and "prepare_execution" not in actions
    assert host.state["api_version"] == "v1"
    assert host.state["target_execution_version"] == "v3"


def test_pinned_project_retains_its_old_execution_owner():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.pinned = True
    result = host.deployer(record).promote("v2")
    assert result["status"] == "waiting_for_handoffs"
    assert result["pinned"][0]["runtime_id"] == "old"
    actions = [action for action, _ in host.calls]
    assert actions.count("retire") == 1
    assert host.state["projects"][0]["runtime_id"] == "old"


def test_code_rollback_keeps_data_committed_on_newer_code():
    host, record = Host(), {"active": "v2", "previous": "v1"}
    host.state["api_version"] = "v2"
    host.state["projects"][0]["runtime_version"] = "v2"
    host.data["after-promotion"] = "also keep"
    host.deployer(record).rollback("v1")
    assert host.state["api_version"] == "v1"
    assert host.data == {"continuing": "keep", "after-promotion": "also keep"}
    actions = [action for action, _ in host.calls]
    assert "rollback_code" in actions
    assert "migrate" not in actions


def test_failed_migration_prevents_promotion_and_preserves_journal():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.migration_fails = True
    with pytest.raises(RuntimeError, match="incompatible migration"):
        host.deployer(record).promote("v2")
    assert "promote_api" not in [action for action, _ in host.calls]
    assert host.state["api_version"] == "v1"
    assert record["runtime_deployment"]["state"] == "running"


def _stall_then_recover(
    host, *, version="v2", source_fence=1, recovery_phase="verified"
):
    """Stall the first handoff, then let Core recover the project itself."""
    stalled = []
    original = host.post

    def post(path, request):
        receipt = original(path, request)
        if request["action"] == "handoff" and not stalled:
            # Core accepted the request, but the source never reached a safe
            # boundary: ownership stays with the old worker.
            stalled.append(request["parameters"]["target_runtime_id"])
            host.state["projects"][0].update(
                runtime_id="old",
                runtime_version="v1",
                fencing_token=1,
                phase="finishing",
                target_version="v2",
                admission_held=True,
            )
        return receipt

    return post, stalled


def _recover(host, *, runtime_version, source_fence=1, phase="verified", blockers=None):
    source = host.state["projects"][0]["runtime_id"]
    host.live_runtimes.pop(source, None)
    host.live_runtimes["recovered"] = runtime_version
    host._refresh_resident_versions()
    host.draining = {
        key: value
        for key, value in getattr(host, "draining", {}).items()
        if key != host.state["projects"][0]["project_id"]
    }
    host.state["projects"][0].update(
        runtime_id="recovered",
        runtime_version=runtime_version,
        fencing_token=source_fence + 1,
        phase=phase,
        target_version=runtime_version,
        admission_held=phase != "verified",
        blockers=blockers or [],
        recovery={
            "operation_id": "auto-recovery",
            "source_runtime_id": source,
            "source_fencing_token": source_fence,
            "target_runtime_id": "recovered",
            "target_fencing_token": source_fence + 1,
            "phase": phase,
        },
    )
    host.state["revision"] += 1


def _with_processes(host):
    get = host.get

    def read(path):
        value = get(path)
        value["processes"] = [
            {
                "runtime_id": runtime_id,
                "version": version,
                "role": "execution",
                "state": "ready",
                "ready_verified": True,
            }
            for runtime_id, version in host.live_runtimes.items()
        ]
        return value

    return read


def _recovery_deployer(host, record):
    deployer = host.deployer(record)
    deployer.get = _with_processes(host)
    return deployer


def test_stalled_handoff_adopts_core_recovery_onto_the_new_version():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.hold_unverified = True
    deployer = _recovery_deployer(host, record)
    deployer.post, stalled = _stall_then_recover(host)
    assert deployer.promote("v2")["status"] == "waiting_for_handoffs"
    target = stalled[0]

    # The operator stops the stalled source; Core recovers the project onto a
    # fresh worker of the target version that this deployer never prepared.
    _recover(host, runtime_version="v2")
    host.hold_unverified = False
    result = _recovery_deployer(host, record).promote("v2")

    assert result["status"] == "promoted"
    assert target not in host.live_runtimes
    assert [action for action, _ in host.calls].count("handoff") == 1
    adopted = record["runtime_deployment"]["reconciled_recoveries"]["project"]
    assert adopted["runtime_id"] == "recovered"
    assert adopted["recovery_operation_id"] == "auto-recovery"
    assert adopted["source_runtime_id"] == "old"


def test_recovery_onto_the_prepared_target_completes_without_retiring_it():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.hold_unverified = True
    deployer = _recovery_deployer(host, record)
    deployer.post, stalled = _stall_then_recover(host)
    assert deployer.promote("v2")["status"] == "waiting_for_handoffs"
    target = stalled[0]

    # Core stopped the stalled source and recovered the project onto the idle
    # target this deployer prepared; the source process is already gone.
    _recover(host, runtime_version="v2")
    project = host.state["projects"][0]
    host.live_runtimes[target] = host.live_runtimes.pop("recovered")
    project["runtime_id"] = project["recovery"]["target_runtime_id"] = target
    host.hold_unverified = False
    result = _recovery_deployer(host, record).promote("v2")

    assert result["status"] == "promoted"
    assert host.state["projects"][0]["runtime_id"] == target
    assert target in host.live_runtimes
    retired = [
        parameters["runtime_id"]
        for action, parameters in host.calls
        if action == "retire"
    ]
    assert target not in retired and "old" not in retired


def test_recovery_from_an_older_grant_is_not_adopted():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.hold_unverified = True
    deployer = _recovery_deployer(host, record)
    deployer.post, _ = _stall_then_recover(host)
    deployer.promote("v2")
    # The journaled source grant was fence 1; a recovery that started from an
    # earlier grant proves nothing about this deployment's source.
    _recover(host, runtime_version="v2", source_fence=0)
    host.state["projects"][0]["fencing_token"] = 2
    host.state["projects"][0]["recovery"]["target_fencing_token"] = 2
    result = _recovery_deployer(host, record).promote("v2")
    assert result["status"] == "waiting_for_handoffs"
    assert "reconciled_recoveries" not in record["runtime_deployment"]


def test_unverified_recovery_keeps_waiting_with_its_blocker():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.hold_unverified = True
    deployer = _recovery_deployer(host, record)
    deployer.post, _ = _stall_then_recover(host)
    deployer.promote("v2")
    _recover(
        host,
        runtime_version="v2",
        phase="transferred",
        blockers=["Target runtime recovered has not verified restoration"],
    )
    result = _recovery_deployer(host, record).promote("v2")
    assert result["status"] == "waiting_for_handoffs"
    assert "reconciled_recoveries" not in record["runtime_deployment"]


def test_recovery_onto_the_old_version_hands_off_again_under_a_new_generation():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.hold_unverified = True
    deployer = _recovery_deployer(host, record)
    deployer.post, stalled = _stall_then_recover(host)
    deployer.promote("v2")
    _recover(host, runtime_version="v1")
    host.hold_unverified = False
    result = _recovery_deployer(host, record).promote("v2")

    assert result["status"] == "promoted"
    project = host.state["projects"][0]
    assert project["runtime_version"] == "v2"
    assert "recovered" not in host.live_runtimes
    assert stalled[0] not in host.live_runtimes
    journal = record["runtime_deployment"]
    assert journal["handoff_generation"] == {"project": 1}
    handoffs = [step for step in journal["steps"] if step.startswith("handoff/")]
    assert len(handoffs) == 2 and any(step.endswith(":g1") for step in handoffs)


def _with_operation_reads(host, deployer):
    """Answer operation reads as Core does: 409 for an ID it never saved."""
    status = deployer.get

    def read(path):
        if not path.startswith("deployment/operations/"):
            return status(path)
        operation_id = path.rsplit("/", 1)[1]
        if operation_id not in host.receipts:
            raise HTTPError(path, 409, "operation is unavailable", {}, None)
        return host.receipts[operation_id]

    deployer.get = read
    return deployer


def _promote_until(host, record, action, failure):
    """Run a promotion whose ``action`` request fails before Core saves it."""
    deployer = host.deployer(record)
    post = deployer.post

    def fail(path, request):
        if request["action"] == action:
            raise failure
        return post(path, request)

    deployer.post = fail
    with pytest.raises(type(failure)):
        deployer.promote("v2")


def test_an_operation_that_was_never_sent_does_not_block_rollback():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    _promote_until(host, record, "target_execution", module.OperationNotSent("refused"))

    result = _with_operation_reads(host, host.deployer(record)).rollback("v1")

    assert result["status"] == "promoted"
    assert record["runtime_deployment"]["action"] == "rollback"
    assert record["active"] == host.state["api_version"] == "v1"


def test_an_operation_with_an_unknown_outcome_still_blocks_rollback():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    _promote_until(host, record, "target_execution", TimeoutError("timed out"))
    # A later refused attempt does not prove that the first one never arrived.
    _promote_until(host, record, "target_execution", module.OperationNotSent("refused"))

    with pytest.raises(RuntimeError, match="may have been sent"):
        _with_operation_reads(host, host.deployer(record)).rollback("v1")
    assert record["runtime_deployment"]["action"] == "promote"

    # Running the promotion again settles it under the same operation ID.
    assert host.deployer(record).promote("v2")["status"] == "promoted"


def test_an_entry_from_before_the_sent_mark_still_blocks_rollback():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    _promote_until(host, record, "target_execution", module.OperationNotSent("refused"))
    for entry in record["runtime_deployment"]["steps"].values():
        del entry["dispatched"]

    with pytest.raises(RuntimeError, match="may have been sent"):
        _with_operation_reads(host, host.deployer(record)).rollback("v1")


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _grace_deployer(host, record, clock, *, grace=60):
    deployer = module.StagedDeployer(
        record,
        get=_with_processes(host),
        post=host.post,
        save=lambda value: host.saved.append(copy.deepcopy(value)),
        verify=lambda version: (Path("/retained") / version, "a" * 64),
        handoff_grace_seconds=grace,
        recovery_wait_seconds=120,
        poll_seconds=5,
        clock=clock,
        sleep=clock.sleep,
    )
    return deployer


def _evict_then_recover(host, deployer, clock):
    """Core's side: a stopped source's project is recovered a little later."""
    stopped = []
    post = deployer.post

    def evicting_post(path, request):
        receipt = post(path, request)
        if request["action"] == "evict_execution":
            owner = request["parameters"]["expected_owner"]
            stopped.append((owner, clock.now))
            host.live_runtimes.pop(owner["runtime_id"], None)
            receipt["result"] = {**owner, "affected_project_ids": [owner["project_id"]]}
        return receipt

    get = deployer.get

    def recovering_get(path):
        if stopped and clock.now >= stopped[-1][1] + 20:
            project = host.state["projects"][0]
            if project.get("runtime_id") == stopped[-1][0]["runtime_id"]:
                _recover(host, runtime_version="v2")
        return get(path)

    deployer.post, deployer.get = evicting_post, recovering_get
    return stopped


def test_stalled_handoff_stops_its_source_after_grace_and_completes():
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()
    host.hold_unverified = True
    deployer = _grace_deployer(host, record, clock)
    deployer.post, _ = _stall_then_recover(host)
    stopped = _evict_then_recover(host, deployer, clock)

    result = deployer.promote("v2")

    assert result["status"] == "promoted"
    assert len(stopped) == 1
    owner, at = stopped[0]
    assert owner == {"project_id": "project", "runtime_id": "old", "fencing_token": 1}
    assert at - 1_000.0 >= 60
    journal = record["runtime_deployment"]
    assert journal["evicted_sources"]["project"]["runtime_id"] == "old"
    assert journal["reconciled_recoveries"]["project"]["runtime_id"] == "recovered"
    assert host.state["projects"][0]["runtime_version"] == "v2"


def test_a_project_recovered_onto_the_old_version_gets_its_own_grace():
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()
    host.hold_unverified = True
    deployer = _grace_deployer(host, record, clock)
    stall, _ = _stall_then_recover(host)
    recovered_at, evicted_after = [], []

    class SecondEviction(Exception):
        pass

    def post(path, request):
        if request["action"] == "evict_execution" and recovered_at:
            evicted_after.append(clock.now - recovered_at[0])
            raise SecondEviction
        receipt = stall(path, request)
        if request["action"] == "evict_execution":
            _recover(host, runtime_version="v1")
            recovered_at.append(clock.now)
        elif request["action"] == "handoff" and recovered_at:
            # The new owner does not reach a safe boundary either.
            host.state["projects"][0].update(
                runtime_id="recovered",
                runtime_version="v1",
                fencing_token=2,
                phase="finishing",
                admission_held=True,
            )
        return receipt

    deployer.post = post
    with pytest.raises(SecondEviction):
        deployer.promote("v2")
    assert evicted_after[0] >= 60


def test_pinned_project_is_stopped_after_grace_instead_of_blocking():
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()
    host.pinned = True
    deployer = _grace_deployer(host, record, clock)
    stopped = _evict_then_recover(host, deployer, clock)

    result = deployer.promote("v2")

    assert result["status"] == "promoted"
    assert [owner["runtime_id"] for owner, _ in stopped] == ["old"]
    assert host.state["projects"][0]["runtime_id"] == "recovered"


def test_without_grace_a_stalled_handoff_reports_and_never_stops_its_source():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.hold_unverified = True
    deployer = _recovery_deployer(host, record)
    deployer.post, _ = _stall_then_recover(host)
    assert deployer.promote("v2")["status"] == "waiting_for_handoffs"
    assert "evict_execution" not in [action for action, _ in host.calls]


def test_promotion_reports_each_phase_duration():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    result = host.deployer(record).promote("v2")
    assert result["status"] == "promoted"
    steps = [step["step"] for step in result["timings"]["steps"]]
    assert steps == [
        "stage_migrate_host_and_api",
        "target_execution",
        "project_handoffs",
    ]
    assert all(step["seconds"] >= 0 for step in result["timings"]["steps"])
    assert result["timings"]["total_seconds"] >= 0


IDLE_SESSION = "harness_sessions 7f265d4f remains idle; its restoration is unavailable"


def test_idle_unrestorable_sessions_are_stopped_without_waiting_out_grace():
    """Idle harness sessions Core cannot restore never hand off by
    themselves; the source is stopped at once instead of after the grace."""
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()
    host.pinned = True
    original = host.post

    def post(path, request):
        receipt = original(path, request)
        if request["action"] == "handoff":
            host.state["projects"][0]["blockers"] = [
                IDLE_SESSION,
                IDLE_SESSION.replace("7f265d4f", "df734f1a"),
            ]
        return receipt

    host.post = post
    deployer = _grace_deployer(host, record, clock, grace=180)
    stopped = _evict_then_recover(host, deployer, clock)

    assert deployer.promote("v2")["status"] == "promoted"
    assert [owner["runtime_id"] for owner, _ in stopped] == ["old"]
    assert stopped[0][1] - 1_000.0 < 180


@pytest.mark.parametrize(
    ("blockers", "earliest", "latest"),
    [
        (
            [
                "More than 100 active project records need reconciliation; "
                "retain their runtime for review"
            ],
            0,
            30,
        ),
        (
            [
                "tool_calls tool-call-1 remains running; its restoration is unavailable",
                "tool_calls tool-call-2 remains running; its restoration is unavailable",
                "Project changed during handoff inventory; retry",
            ],
            30,
            60,
        ),
    ],
)
def test_structural_blockers_stop_the_source_without_the_full_grace(
    blockers, earliest, latest
):
    """Blockers that never clear while the source runs are stopped early: an
    over-bound inventory at once, an unchanged unrestorable record once it
    has stayed the same for the settle period."""
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()
    host.pinned = True
    original = host.post

    def post(path, request):
        receipt = original(path, request)
        if request["action"] == "handoff":
            host.state["projects"][0]["blockers"] = list(blockers)
        return receipt

    host.post = post
    deployer = _grace_deployer(host, record, clock, grace=180)
    stopped = _evict_then_recover(host, deployer, clock)

    assert deployer.promote("v2")["status"] == "promoted"
    assert [owner["runtime_id"] for owner, _ in stopped] == ["old"]
    assert earliest <= stopped[0][1] - 1_000.0 < latest


def test_other_blockers_still_get_their_grace():
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()
    host.pinned = True
    original = host.post

    def post(path, request):
        receipt = original(path, request)
        if request["action"] == "handoff":
            host.state["projects"][0]["blockers"] = [
                IDLE_SESSION,
                "An accepted provider turn is finishing on its current runtime",
            ]
        return receipt

    host.post = post
    deployer = _grace_deployer(host, record, clock, grace=180)
    stopped = _evict_then_recover(host, deployer, clock)

    assert deployer.promote("v2")["status"] == "promoted"
    assert stopped[0][1] - 1_000.0 >= 180


def test_promotion_retires_unowned_workers_of_older_versions():
    """A spare old worker owns no project but stays resident, which would
    hold the next release at "execution staged"; promotion retires it."""
    host, record = Host(), {"active": "v1", "pending": "v2"}
    host.live_runtimes["spare-old"] = "v1"
    host._refresh_resident_versions()
    deployer = _recovery_deployer(host, record)

    assert deployer.promote("v2")["status"] == "promoted"
    retired = [
        values["runtime_id"] for action, values in host.calls if action == "retire"
    ]
    assert "spare-old" in retired
    assert host.state["resident_versions"] == ["v2"]


def _status_reads_with_moved_projects(count):
    host, record = Host(), {"active": "v1", "pending": "v2"}
    for index in range(count):
        runtime_id = f"moved-{index}"
        host.state["projects"].append(
            {
                "project_id": f"moved-{index}",
                "runtime_id": runtime_id,
                "runtime_version": "v2",
                "fencing_token": 2,
                "phase": "verified",
            }
        )
        host.live_runtimes[runtime_id] = "v2"
    reads = []
    get = host.get

    def counting_get(path):
        reads.append(path)
        return get(path)

    deployer = host.deployer(record)
    deployer.get = counting_get
    assert deployer.promote("v2")["status"] == "promoted"
    return len(reads)


GATE_SPEC = importlib.util.spec_from_file_location(
    "staged_deployer_gate", SOURCE.with_name("nebula_deploy_gate.py")
)
gate = importlib.util.module_from_spec(GATE_SPEC)
GATE_SPEC.loader.exec_module(gate)


class FlakyCore(gate.CoreClient):
    """The real promotion read path over the fake host, failing on cue."""

    def __init__(self, host, *, fail_from_read, failures):
        super().__init__("http://127.0.0.1:8000", "inert")
        self.host, self.fail_from_read = host, fail_from_read
        self.failures, self.reads = list(failures), 0

    def _get_once(self, path, parameters):
        self.reads += 1
        if self.reads >= self.fail_from_read and self.failures:
            raise self.failures.pop(0)
        return self.host.get(path)


def _flaky_deployer(monkeypatch, host, record, failures, *, fail_from_read=3):
    clock, sleeps = [0.0], []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gate.time, "sleep", sleep)
    core = FlakyCore(host, fail_from_read=fail_from_read, failures=failures)
    deployer = host.deployer(record)
    deployer.get = core.read
    return deployer, sleeps


def _http(code):
    return gate.HTTPError("http://core", code, "answer", {}, None)


def _dispatched_once(host):
    actions = [action for action, _ in host.calls]
    assert len(host.calls) == len({(a, repr(v)) for a, v in host.calls})
    return actions


def test_status_read_failing_twice_with_500_lets_promotion_continue(monkeypatch):
    host, record = Host(), {"active": "v1", "pending": "v2"}
    deployer, sleeps = _flaky_deployer(
        monkeypatch, host, record, [_http(500), _http(500)]
    )
    assert deployer.promote("v2")["status"] == "promoted"
    assert sleeps == [2.0, 4.0]
    assert host.state["projects"][0]["runtime_version"] == "v2"
    assert _dispatched_once(host).count("handoff") == 1


def test_persistent_500_stops_after_the_bound_and_the_rerun_resumes(monkeypatch):
    host, record = Host(), {"active": "v1", "pending": "v2"}
    deployer, sleeps = _flaky_deployer(monkeypatch, host, record, [_http(500)] * 200)
    with pytest.raises(gate.CoreUnavailable, match="re-run `nebula_deployer promote`"):
        deployer.promote("v2")
    assert sum(sleeps) <= gate.TRANSIENT_BUDGET_SECONDS
    journal_id = record["runtime_deployment"]["id"]
    sent_before = len(host.calls)
    # Core answers again; the next run resumes the same journal.
    assert host.deployer(record).promote("v2")["status"] == "promoted"
    assert record["runtime_deployment"]["id"] == journal_id
    assert len(host.calls) >= sent_before
    assert _dispatched_once(host).count("promote_api") == 1


def test_status_read_answered_4xx_fails_at_once(monkeypatch):
    host, record = Host(), {"active": "v1", "pending": "v2"}
    deployer, sleeps = _flaky_deployer(monkeypatch, host, record, [_http(403)])
    with pytest.raises(gate.HTTPError) as raised:
        deployer.promote("v2")
    assert raised.value.code == 403 and sleeps == []


def test_projects_already_moved_share_one_status_read_per_pass():
    # Deployment status lists every project; one read per skipped project made
    # a pass over a thousand projects take minutes.
    # The move of the first project ends with one fresh read for the rest.
    assert (
        _status_reads_with_moved_projects(200)
        <= _status_reads_with_moved_projects(0) + 1
    )


def _draining_host(count, *, drain_reads):
    """A host whose projects each drain for ``drain_reads`` status reads.

    Core keeps a requested project on its source in phase ``finishing`` until
    its admitted work ends, then transfers and verifies it on the target.
    ``drain_reads`` maps a project index to its drain length; ``None`` never
    finishes on its own.
    """
    host = Host()
    host.state["projects"] = [
        {
            "project_id": f"project-{index}",
            "runtime_id": f"old-{index}",
            "runtime_version": "v1",
            "fencing_token": 1,
            "phase": None,
        }
        for index in range(count)
    ]
    host.live_runtimes = {f"old-{index}": "v1" for index in range(count)}
    host.draining = {}
    host.events = []
    post, get = host.post, host.get

    def draining_post(path, request):
        if request["action"] != "handoff" or request["operation_id"] in host.receipts:
            return post(path, request)
        values = request["parameters"]
        project = next(
            item
            for item in host.state["projects"]
            if item["project_id"] == values["project_id"]
        )
        index = int(values["project_id"].rsplit("-", 1)[1])
        host.calls.append(("handoff", values.copy()))
        host.events.append(("handoff", values["project_id"]))
        host.draining[values["project_id"]] = [
            drain_reads.get(index, 0),
            values["target_runtime_id"],
        ]
        project.update(phase="finishing", target_version="v2", admission_held=True)
        host.state["revision"] += 1
        receipt = {
            "operation_id": request["operation_id"],
            "action": "handoff",
            "state": "succeeded",
            "result": {},
        }
        host.receipts[request["operation_id"]] = receipt
        return receipt

    def draining_get(path):
        for project_id, entry in list(host.draining.items()):
            remaining, target = entry
            if remaining is None:
                continue
            if remaining > 0:
                entry[0] -= 1
                continue
            project = next(
                item
                for item in host.state["projects"]
                if item["project_id"] == project_id
            )
            project.update(
                runtime_id=target,
                runtime_version="v2",
                phase="verified",
                admission_held=False,
                fencing_token=project["fencing_token"] + 1,
            )
            host.events.append(("verified", project_id))
            del host.draining[project_id]
            host.state["revision"] += 1
        return get(path)

    host.post, host.get = draining_post, draining_get
    return host


def _in_flight_peak(host):
    """Most handoffs requested and not yet verified at one time."""
    peak = current = 0
    for kind, _ in host.events:
        current += 1 if kind == "handoff" else -1
        peak = max(peak, current)
    return peak


def _concurrent_deployer(host, record, clock, *, concurrency, grace=600):
    deployer = _grace_deployer(host, record, clock, grace=grace)
    deployer.handoff_concurrency = concurrency
    return deployer


def test_projects_hand_off_together_instead_of_one_drain_after_another():
    host = _draining_host(4, drain_reads={index: 6 for index in range(4)})
    record, clock = {"active": "v1", "pending": "v2"}, Clock()

    result = _concurrent_deployer(host, record, clock, concurrency=4).promote("v2")

    assert result["status"] == "promoted"
    # Every project's handoff is requested before the first one verifies.
    first_verified = next(
        index for index, (kind, _) in enumerate(host.events) if kind == "verified"
    )
    assert [kind for kind, _ in host.events[:first_verified]] == ["handoff"] * 4
    assert _in_flight_peak(host) == 4
    assert all(project["runtime_version"] == "v2" for project in host.state["projects"])
    assert not any(runtime.startswith("old-") for runtime in host.live_runtimes)


def test_handoffs_stay_within_the_concurrency_limit():
    host = _draining_host(5, drain_reads={index: 4 for index in range(5)})
    record, clock = {"active": "v1", "pending": "v2"}, Clock()
    deployer = _concurrent_deployer(host, record, clock, concurrency=2)

    first = deployer._move_projects(deployer._journal("promote", "v2"), "v2")
    assert first["status"] == "waiting_for_handoffs"
    assert [action for action, _ in host.calls].count("prepare_execution") == 2
    queued = [row for row in first["pending"] if row["detail"].startswith("Queued")]
    assert len(queued) == 3

    deployer.sleep(5)
    deployer._sent.clear()
    result = deployer.promote("v2")

    assert result["status"] == "promoted"
    assert _in_flight_peak(host) == 2
    assert [action for action, _ in host.calls].count("prepare_execution") == 5
    assert not any(runtime.startswith("old-") for runtime in host.live_runtimes)


def test_a_stalled_project_does_not_hold_back_the_others():
    # project-0 never drains; the others finish quickly and must not wait for
    # project-0's grace period and recovery.
    host = _draining_host(3, drain_reads={0: None, 1: 1, 2: 1})
    record, clock = {"active": "v1", "pending": "v2"}, Clock()
    deployer = _concurrent_deployer(host, record, clock, concurrency=3, grace=60)
    stopped = _evict_then_recover(host, deployer, clock)
    retired_at = {}
    post = deployer.post

    def recording_post(path, request):
        if request["action"] == "retire":
            retired_at.setdefault(request["parameters"]["runtime_id"], clock.now)
        return post(path, request)

    deployer.post = recording_post

    result = deployer.promote("v2")

    assert result["status"] == "promoted"
    assert [owner["runtime_id"] for owner, _ in stopped] == ["old-0"]
    _, evicted_at = stopped[0]
    assert retired_at["old-1"] < evicted_at and retired_at["old-2"] < evicted_at
    assert host.state["projects"][0]["runtime_id"] == "recovered"
    assert [project["runtime_version"] for project in host.state["projects"]] == [
        "v2"
    ] * 3


def test_a_stopped_source_frees_its_handoff_slot_while_core_recovers():
    # project-0 never drains and is stopped after its grace; Core recovers it
    # 20 s later. Its slot must go to project-1 at once, not after recovery.
    host = _draining_host(2, drain_reads={0: None, 1: 1})
    record, clock = {"active": "v1", "pending": "v2"}, Clock()
    deployer = _concurrent_deployer(host, record, clock, concurrency=1, grace=60)
    stopped = _evict_then_recover(host, deployer, clock)
    handed_off_at = {}
    post = deployer.post

    def recording_post(path, request):
        if request["action"] == "handoff":
            handed_off_at.setdefault(request["parameters"]["project_id"], clock.now)
        return post(path, request)

    deployer.post = recording_post

    assert deployer.promote("v2")["status"] == "promoted"
    _, evicted_at = stopped[0]
    assert handed_off_at["project-1"] < evicted_at + 20


def test_a_draining_handoff_is_held_from_its_receipt_without_a_status_read():
    # Core's handoff receipt carries the project's row; a transfer still
    # draining there is held without reading the whole deployment again.
    host = _draining_host(3, drain_reads={index: 4 for index in range(3)})
    post = host.post

    def post_with_summary(path, request):
        receipt = post(path, request)
        if request["action"] == "handoff":
            row = next(
                item
                for item in host.state["projects"]
                if item["project_id"] == request["parameters"]["project_id"]
            )
            receipt["result"] = {"project": copy.deepcopy(row)}
        return receipt

    host.post = post_with_summary
    record, clock = {"active": "v1", "pending": "v2"}, Clock()
    deployer = _concurrent_deployer(host, record, clock, concurrency=3)
    reads = []
    get = deployer.get
    deployer.get = lambda path: reads.append(path) or get(path)

    first = deployer._move_projects(deployer._journal("promote", "v2"), "v2")

    assert first["status"] == "waiting_for_handoffs"
    assert [action for action, _ in host.calls].count("handoff") == 3
    # One read to start, one before each later project, one for the report.
    assert len(reads) == 4

    deployer._sent.clear()
    assert deployer.promote("v2")["status"] == "promoted"


def test_handoff_concurrency_must_be_positive():
    host, record = Host(), {"active": "v1", "pending": "v2"}
    with pytest.raises(ValueError):
        module.StagedDeployer(
            record,
            get=host.get,
            post=host.post,
            save=lambda value: None,
            verify=lambda version: (Path("/retained") / version, "a" * 64),
            handoff_concurrency=0,
        )


def _serving_deployer(host, record, clock, answer):
    deployer = _grace_deployer(host, record, clock)
    deployer.not_serving = answer
    deployer.serving_wait_seconds = 600
    return deployer


def test_promotion_waits_until_a_moved_project_answers():
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()
    began = clock.now
    asked = []

    def answer(project_id):
        # Core already reports the move as verified when this is first asked.
        assert host.state["projects"][0]["phase"] == "verified"
        asked.append(project_id)
        return "HTTP 503: starting" if clock.now < began + 200 else None

    result = _serving_deployer(host, record, clock, answer).promote("v2")

    assert result["status"] == "promoted"
    assert clock.now >= began + 200
    assert set(asked) == {"project"}
    assert result["timings"]["steps"][-1]["step"] == "projects_serving"


def test_a_project_that_never_answers_is_named_instead_of_reported_promoted():
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()

    result = _serving_deployer(
        host, record, clock, lambda _project: "HTTP 503: starting"
    ).promote("v2")

    assert result["status"] == "promoted_not_serving"
    [silent] = result["not_serving"]
    assert silent["project_id"] == "project"
    assert silent["runtime_id"] == host.state["projects"][0]["runtime_id"]
    assert silent["detail"] == "HTTP 503: starting"
    # The move itself is finished; a rerun has nothing left to promote.
    assert record["runtime_deployment"]["state"] == "complete"
    assert record["pending"] is None


def test_an_idle_project_without_a_worker_is_not_waited_for():
    host, record, clock = Host(), {"active": "v1", "pending": "v2"}, Clock()
    host.auto_retire_no_chat = True

    def answer(project_id):
        raise AssertionError("an idle project was asked")

    result = _serving_deployer(host, record, clock, answer).promote("v2")

    assert result["status"] == "promoted"
