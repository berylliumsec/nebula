"""Project admission recovers from a transient worker-start failure on its own."""

import asyncio
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from nebula.v3 import runtime_auto_admission
from nebula.v3.database import (
    DeploymentHostRow,
    EntityRow,
    ProjectAdmissionHoldRow,
    ProjectHandoffRow,
    ProjectOwnershipRow,
    RuntimeProcessRow,
)
from nebula.v3.chat import ChatCompletionRequest, ChatService
from nebula.v3.chat_queue import ChatQueueService, QueueWrite
from nebula.v3.chat_turn_ledger import ChatTurnLedger
from nebula.v3.deployment_recovery import checkpoint as operation_checkpoint
from nebula.v3.domain import (
    AgentRun,
    ChatGoal,
    ChatQueue,
    ChatSession,
    ChatSubagent,
    ChatTurn,
    Engagement,
    EngagementExport,
    HarnessTurn,
    KnowledgeSource,
    ProjectHold,
    utc_now,
)
from nebula.v3.project_holds import HoldRelease, ProjectHoldService
from nebula.v3.runtime_auto_admission import RuntimeAutoAdmission
from nebula.v3.runtime_own_work import ProjectOwnWork
from nebula.v3.runtime_coordination import (
    CoordinationConflict,
    OperationRejected,
    ProjectLease,
)
from nebula.v3.supervisor import RuntimeSupervisor
from tests.v3.test_chat import FakeProvider, _profile
from tests.v3.test_deployment_lifecycle import host as host, manifest, worker
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _ready_worker(coordinator, runtime_id):
    await coordinator.coordination.register_runtime(runtime_id, "retry")
    async with coordinator.database.session() as session:
        session.add(
            RuntimeProcessRow(
                runtime_id=runtime_id,
                version="retry",
                role="execution",
                pid=0,
                process_birth="synthetic-no-process",
                endpoint="unix:///synthetic/" + runtime_id,
                credential_reference="synthetic-" + runtime_id,
                state="ready",
                updated_at_ms=0,
            )
        )


@pytest.fixture
async def admission(host, monkeypatch):
    coordinator, store = host
    await coordinator.stage(
        manifest("retry", features=["project.quiesce/v1"]),
        Path("/isolated/retry"),
        "e" * 64,
    )
    await coordinator.coordination.register_runtime("api", "retry", role="api")
    await coordinator.target_execution("retry")
    async with coordinator.database.session() as session:
        (await session.get(DeploymentHostRow, "host")).api_runtime_id = "api"
    value = SimpleNamespace(
        coordinator=coordinator,
        store=store,
        prepared=[],
        attached=[],
        prepare_failures=[0],
        attach_timeouts=set(),
        attach_lost=set(),
        attach_refused=set(),
        bound={},
        calls=[],
        retired=[],
        diagnostics=[],
    )

    async def prepare(_version):
        if value.prepare_failures[0]:
            value.prepare_failures[0] -= 1
            raise CoordinationConflict("synthetic transient start failure")
        runtime_id = f"retry-worker-{len(value.prepared)}"
        value.prepared.append(runtime_id)
        # Like RuntimeProcessHost.spawn, before the process starts.
        await operation_checkpoint(phase="worker_spawn_intent", runtime_id=runtime_id)
        await _ready_worker(coordinator, runtime_id)
        return SimpleNamespace(runtime_id=runtime_id)

    async def attach(project_id, runtime_id, *, expected_lease=None):
        value.attached.append(runtime_id)
        async with coordinator.database.session() as session:
            process = await session.get(RuntimeProcessRow, runtime_id)
        if process is None or process.state == "retired":
            # The process has exited; its socket refuses the connection.
            raise httpx.ConnectError("synthetic connection refused")
        if project_id in value.attach_refused:
            # Refused before any grant.
            raise httpx.ReadTimeout("synthetic slow first status read")
        lease = expected_lease or await coordinator.coordination.claim_project(
            project_id, runtime_id
        )
        if runtime_id in value.attach_lost:
            # The grant committed, but the call never reached the worker.
            value.attach_lost.discard(runtime_id)
            raise httpx.ConnectTimeout("synthetic lost attach call")
        value.bound[runtime_id] = asdict(lease)
        if runtime_id in value.attach_timeouts:
            # The grant committed, but the slow worker missed the status read.
            value.attach_timeouts.discard(runtime_id)
            raise httpx.ReadTimeout("synthetic slow status read")
        return lease

    async def rpc(runtime_id):
        async def call(operation, _payload, *, timeout):
            assert operation == "execution.status/v1"
            value.calls.append(runtime_id)
            lease = value.bound.get(runtime_id)
            return {
                "runtime_id": runtime_id,
                "state": "ready" if lease else "unassigned",
                "lease": lease,
            }

        async def close():
            return None

        return SimpleNamespace(call=call, close=close)

    async def retire(runtime_id):
        assert await coordinator.retirement_blockers(runtime_id) == []
        value.retired.append(runtime_id)
        async with coordinator.database.session() as session:
            (await session.get(RuntimeProcessRow, runtime_id)).state = "retired"

    def record(*args, **kwargs):
        value.diagnostics.append((args, kwargs))

    monkeypatch.setattr(runtime_auto_admission, "record_caught_exception", record)

    def supervisor_generation():
        """Admission of a fresh supervisor over the same SQL and workers."""
        return RuntimeAutoAdmission(
            SimpleNamespace(
                coordinator=coordinator,
                store=store,
                prepare_execution=prepare,
                attach_execution=attach,
                host=SimpleNamespace(rpc=rpc, retire=retire),
            ),
            default_version="retry",
        )

    value.generation = supervisor_generation
    value.automatic = supervisor_generation()
    return value


async def _chat(value, project_id):
    return await value.store.create(
        ChatSession(
            engagement_id=project_id,
            title="Synthetic chat",
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
        )
    )


async def _hold_reason(value, project_id):
    async with value.coordinator.database.session() as session:
        hold = await session.get(ProjectAdmissionHoldRow, project_id)
        return hold.reason if hold is not None else None


async def _owner(value, project_id):
    async with value.coordinator.database.session() as session:
        owner = await session.get(ProjectOwnershipRow, project_id)
        return owner.runtime_id, owner.fencing_token


async def test_timed_out_attach_does_not_strand_the_next_readmission(admission):
    value = admission
    chat = await value.store.create(
        ChatSession(
            engagement_id="one",
            title="Only chat",
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
        )
    )
    value.attach_timeouts.add("retry-worker-0")
    await value.automatic.reconcile()
    # The attach timed out after its grant committed: the worker owns it.
    assert value.prepared == ["retry-worker-0"]
    assert await _owner(value, "one") == ("retry-worker-0", 1)
    await value.automatic.reconcile()
    assert value.prepared == ["retry-worker-0"]

    # Archiving the only chat retires that worker.
    chat = await value.store.update(
        ChatSession,
        chat.id,
        {"metadata": {"archived_at": "2026-11-14T00:00:00+00:00"}},
        expected_revision=chat.revision,
    )
    lease = ProjectLease("one", "retry-worker-0", 1)
    assert await value.coordinator.request_project_retirement(lease) is True
    checkpoint = await value.coordinator.quiesce_checkpoint(lease, local_blockers=[])
    await value.coordinator.release_quiesced_project(lease, checkpoint=checkpoint)
    async with value.coordinator.database.session() as session:
        (await session.get(RuntimeProcessRow, "retry-worker-0")).state = "retired"

    # Reopening the chat starts a fresh worker instead of retrying the dead one.
    await value.store.update(
        ChatSession,
        chat.id,
        {"metadata": {}},
        expected_revision=chat.revision,
    )
    await value.automatic.reconcile()
    assert value.prepared == ["retry-worker-0", "retry-worker-1"]
    assert "retry-worker-0" not in value.attached[1:]
    assert await _owner(value, "one") == ("retry-worker-1", 2)


async def test_transient_start_failure_retries_with_backoff_without_a_revision_change(
    admission, monkeypatch
):
    value = admission
    monkeypatch.setattr(
        runtime_auto_admission,
        "_ADMISSION_BACKOFF_SECONDS",
        (0.2, 0.2, 0.2),
        raising=False,
    )
    await value.store.create(
        ChatSession(
            engagement_id="one",
            title="Waiting chat",
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
        )
    )
    value.prepare_failures[0] = 1
    await value.automatic.reconcile()
    assert value.prepared == [] and await _owner(value, "one") == (None, 0)
    # Within the delay the project is not retried, and it does not hold up
    # another project that can be admitted now.
    await value.store.create(
        ChatSession(
            engagement_id="two",
            title="Other chat",
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
        )
    )
    await value.automatic.reconcile()
    assert value.prepared == ["retry-worker-0"]
    assert await _owner(value, "two") == ("retry-worker-0", 1)
    # Nothing changed the host or memory policy, yet the delay elapses and
    # the failed project is admitted.
    await asyncio.sleep(0.25)
    await value.automatic.reconcile()
    assert value.prepared == ["retry-worker-0", "retry-worker-1"]
    assert await _owner(value, "one") == ("retry-worker-1", 1)
    [(args, kwargs)] = value.diagnostics
    assert args[1] == "runtime.project_admission.waiting"
    assert "retries" in args[2]
    assert kwargs["metadata"] == {"entity_id": "one", "kind": "project", "attempt": 1}


async def test_persistent_start_failure_names_its_project_and_keeps_retrying(
    admission, monkeypatch
):
    value = admission
    monkeypatch.setattr(
        runtime_auto_admission, "_ADMISSION_BACKOFF_SECONDS", (0.01,), raising=False
    )
    persistent = getattr(runtime_auto_admission, "_ADMISSION_PERSISTENT", 5)
    await value.store.create(
        ChatSession(
            engagement_id="one",
            title="Stuck chat",
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
        )
    )
    value.prepare_failures[0] = persistent
    for _attempt in range(persistent):
        await value.automatic.reconcile()
        await asyncio.sleep(0.02)
    messages = [args[2] for args, _kwargs in value.diagnostics]
    attempts = [kwargs["metadata"]["attempt"] for _args, kwargs in value.diagnostics]
    assert attempts == list(range(1, persistent + 1))
    assert all("retries" in message for message in messages[:-1])
    assert "keeps failing" in messages[-1] and "memory budget" in messages[-1]
    # Once the cause clears, the next retry admits the project.
    await value.automatic.reconcile()
    assert await _owner(value, "one") == ("retry-worker-0", 1)


async def test_attach_keeps_polling_through_a_slow_status_read(admission):
    value = admission
    await _ready_worker(value.coordinator, "slow-worker")
    calls = []

    class Client:
        async def call(self, operation, payload, *, timeout):
            calls.append(operation)
            if operation == "execution.attach/v1":
                self.lease = payload
                return {}
            if not hasattr(self, "lease"):
                return {
                    "runtime_id": "slow-worker",
                    "lease": None,
                    "state": "unassigned",
                }
            if calls.count("execution.status/v1") == 2:
                raise httpx.ReadTimeout("synthetic slow status read")
            return {"runtime_id": "slow-worker", "lease": self.lease, "state": "ready"}

        async def close(self):
            return None

    async def rpc(_runtime_id):
        return Client()

    supervisor = RuntimeSupervisor.__new__(RuntimeSupervisor)
    supervisor._operations = asyncio.Lock()
    supervisor._active = lambda: None
    supervisor.host = SimpleNamespace(rpc=rpc)
    supervisor.coordinator = value.coordinator
    lease = await supervisor.attach_execution("one", "slow-worker", timeout=5)
    assert lease == ProjectLease("one", "slow-worker", 1)
    assert calls.count("execution.status/v1") == 3
    assert asdict(lease) == {
        "project_id": "one",
        "runtime_id": "slow-worker",
        "fencing_token": 1,
    }


async def test_refused_third_version_target_keeps_new_projects_admitted(
    host, monkeypatch
):
    coordinator, store = host
    await store.create(Engagement(id="three", name="Synthetic three"))
    for project_id, version in (("two", "v1"), ("three", "v2")):
        runtime_id = await worker(host, version)
        await coordinator.coordination.claim_project(project_id, runtime_id)
    api = await worker(host, "v2", "api")
    status = await coordinator.status()
    await coordinator.promote_api(api, expected_revision=status.revision)
    await coordinator.target_execution("v2")
    # v1 and v2 both own projects, so no v3 worker could start.
    with pytest.raises(OperationRejected):
        await coordinator.target_execution("v3")
    prepared = []

    async def prepare(version):
        # Like RuntimeSupervisor.prepare_execution: a refused reservation
        # leaves the candidate staged.
        prepared.append(version)
        runtime_id = await worker(host, version)
        if runtime_id is None:
            raise CoordinationConflict("The execution candidate remains staged")
        return SimpleNamespace(runtime_id=runtime_id)

    async def attach(project_id, runtime_id):
        return await coordinator.coordination.claim_project(project_id, runtime_id)

    diagnostics = []
    monkeypatch.setattr(
        runtime_auto_admission,
        "record_caught_exception",
        lambda *args, **kwargs: diagnostics.append(args),
    )
    automatic = RuntimeAutoAdmission(
        SimpleNamespace(
            coordinator=coordinator,
            store=store,
            prepare_execution=prepare,
            attach_execution=attach,
        ),
        default_version="v1",
    )
    await store.create(
        ChatSession(
            engagement_id="one",
            title="New project chat",
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
        )
    )
    await automatic.reconcile()
    assert prepared == ["v2"] and diagnostics == []
    async with coordinator.database.session() as session:
        owner = await session.get(ProjectOwnershipRow, "one")
        process = await session.get(RuntimeProcessRow, owner.runtime_id)
    assert process.version == "v2"


@pytest.mark.parametrize("handoff_phase", ["requested", "verified"])
async def test_a_rolling_handoff_target_does_not_hold_back_a_cold_project(
    admission, handoff_phase
):
    """The target of an unfinished handoff is known, not a stray worker.

    A rolling release keeps such a target unassigned until its project
    transfers; a cold project's admission must not wait for it. Once that
    handoff is finished (or for any worker no handoff names) the existing
    rule still holds: an unknown unassigned worker needs reconciliation.
    """
    value = admission
    await _ready_worker(value.coordinator, "source")
    source = await value.coordinator.coordination.claim_project("two", "source")
    await _ready_worker(value.coordinator, "rolling-target")
    async with value.coordinator.database.session() as session:
        session.add(
            ProjectHandoffRow(
                project_id="two",
                revision=1,
                source_runtime_id="source",
                source_fencing_token=source.fencing_token,
                target_runtime_id="rolling-target",
                target_version="retry",
                phase=handoff_phase,
                admission_held=handoff_phase == "requested",
                blockers=[],
                checkpoint={},
                admitted_turn_ids=[],
                updated_at_ms=0,
            )
        )
    await value.store.create(
        ChatSession(
            engagement_id="one",
            title="Cold project chat",
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
        )
    )
    await value.automatic.reconcile()
    if handoff_phase == "requested":
        assert value.prepared == ["retry-worker-0"]
        assert (await _owner(value, "one"))[0] == "retry-worker-0"
    else:
        assert value.prepared == []
        # The wait names the worker instead of staying silent.
        assert "rolling-target" in await _hold_reason(value, "one")
    # Either way the unknown worker and the handoff target were left alone.
    assert value.retired == [] and "rolling-target" not in value.attached


@pytest.mark.parametrize("replaced", [False, True])
async def test_a_lost_attach_call_is_sent_again_to_the_owning_worker(
    admission, replaced
):
    value = admission
    await _chat(value, "one")
    value.attach_lost.add("retry-worker-0")
    await value.automatic.reconcile()
    assert await _owner(value, "one") == ("retry-worker-0", 1)
    assert value.bound == {}
    automatic = value.generation() if replaced else value.automatic
    await automatic.reconcile()
    # The same committed grant, never a new one or a second worker.
    assert value.bound == {
        "retry-worker-0": {
            "project_id": "one",
            "runtime_id": "retry-worker-0",
            "fencing_token": 1,
        }
    }
    assert value.prepared == ["retry-worker-0"]
    assert await _owner(value, "one") == ("retry-worker-0", 1)
    assert await _hold_reason(value, "one") is None
    # Once confirmed, no later pass asks the worker again.
    value.calls.clear()
    await automatic.reconcile()
    await automatic.reconcile()
    assert value.calls == [] and value.attached == ["retry-worker-0"] * 2


@pytest.mark.parametrize("side", ["source", "target"])
async def test_an_unfinished_handoff_keeps_its_own_attach_protocol(admission, side):
    value = admission
    await _ready_worker(value.coordinator, "owner")
    await _ready_worker(value.coordinator, "other")
    lease = await value.coordinator.coordination.claim_project("one", "owner")
    source, target = ("owner", "other") if side == "source" else ("other", "owner")
    async with value.coordinator.database.session() as session:
        session.add(
            ProjectHandoffRow(
                project_id="one",
                revision=1,
                source_runtime_id=source,
                source_fencing_token=lease.fencing_token,
                target_runtime_id=target,
                target_version="retry",
                phase="requested" if side == "source" else "transferred",
                admission_held=True,
                blockers=[],
                checkpoint={},
                admitted_turn_ids=[],
                updated_at_ms=0,
            )
        )
    await value.automatic.reconcile()
    assert value.attached == [] and value.calls == []


@pytest.mark.parametrize("replaced", [False, True])
async def test_admission_reuses_its_own_unwanted_worker_for_another_project(
    admission, replaced
):
    value = admission
    chat = await _chat(value, "one")
    value.attach_refused.add("one")
    await value.automatic.reconcile()
    assert value.prepared == ["retry-worker-0"]
    assert (await _owner(value, "one"))[0] is None
    await value.store.update(
        ChatSession,
        chat.id,
        {"metadata": {"archived_at": "2026-11-14T00:00:00+00:00"}},
        expected_revision=chat.revision,
    )
    await _chat(value, "two")
    automatic = value.generation() if replaced else value.automatic
    await automatic.reconcile()
    assert await _owner(value, "two") == ("retry-worker-0", 1)
    assert value.prepared == ["retry-worker-0"] and value.retired == []


async def test_admission_retires_its_own_worker_no_project_wants(admission):
    value = admission
    chat = await _chat(value, "one")
    value.attach_refused.add("one")
    await value.automatic.reconcile()
    # Still wanted: the worker stays through its project's retry delay.
    await value.automatic.reconcile()
    assert value.retired == []
    await value.store.update(
        ChatSession,
        chat.id,
        {"metadata": {"archived_at": "2026-11-14T00:00:00+00:00"}},
        expected_revision=chat.revision,
    )
    await _ready_worker(value.coordinator, "manual-worker")
    await value.generation().reconcile()
    # Only its own; the manually prepared worker is not admission's to end.
    assert value.retired == ["retry-worker-0"]


async def test_archived_projects_do_not_fill_the_admission_batch(admission):
    value = admission
    for index in range(16):
        project = await value.store.create(
            Engagement(id=f"a{index:02}", name=f"Old {index}", status="archived")
        )
        await _chat(value, project.id)
    await _chat(value, "one")
    # The first passes give each untracked project its fencing counter.
    for _pass in range(3):
        await value.automatic.reconcile()
    assert await _owner(value, "one") == ("retry-worker-0", 1)
    assert value.prepared == ["retry-worker-0"]


async def _own_work(value, kind, *, chat_archived=False):
    """Unfinished work of project ``one`` that only its worker can finish."""
    chat = await _chat(value, "one")
    if kind == "goal":
        record = ChatGoal(
            engagement_id="one",
            session_id=chat.id,
            objective="Synthetic objective",
            completion_criteria=["Synthetic criterion"],
            status="running",
        )
    elif kind == "stopped_turn":
        record = ChatTurn(
            engagement_id="one",
            session_id=chat.id,
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
            status="interrupted",
            error="Core stopped before this response completed",
            request_snapshot={"recovery": {"required": True, "cause": "core_restart"}},
        )
    elif kind == "document":
        record = KnowledgeSource(
            engagement_id="one",
            name="synthetic.txt",
            source_type="document",
            status="indexing",
        )
    elif kind == "export":
        record = EngagementExport(engagement_id="one", status="exporting")
    elif kind.endswith(("mission", "foreign_run")):
        record = AgentRun(
            engagement_id="one",
            objective="Synthetic",
            status="queued",
            metadata={"origin": "api"} if kind.endswith("mission") else {},
            backend="harness" if kind == "harness_mission" else "native",
            harness_profile_id="synthetic" if kind == "harness_mission" else None,
            started_at=utc_now() if kind == "started_mission" else None,
        )
    else:
        items = {
            "follow_up": [
                {"id": "a", "status": "sent", "text": "\U0001f600 \\u0000 \x00"},
                {"id": "b", "status": "queued"},
            ],
            "sending_follow_up": [{"id": "a", "status": "sending"}],
            "paused_follow_up": [{"id": "a", "status": "queued"}],
            "reviewed_follow_up": [
                {"id": "a", "status": "needs_review", "turn_id": "turn"},
                {"id": "b", "status": "queued"},
            ],
            "sent_follow_up": [
                {"id": "a", "status": "sent", "text": "\U0001f600 \\u0000 \x00"}
            ],
        }[kind]
        record = ChatQueue(
            engagement_id="one",
            session_id=chat.id,
            paused=kind == "paused_follow_up",
            items=items,
        )
    await value.store.create(record)
    if chat_archived:
        await value.store.update(
            ChatSession,
            chat.id,
            {"metadata": {"archived_at": "2026-11-14T00:00:00+00:00"}},
            expected_revision=chat.revision,
        )
    async with value.coordinator.database.session() as session:
        await value.coordinator.coordination._ensure_project(session, "one")


@pytest.mark.parametrize(
    "kind",
    [
        "goal",
        "stopped_turn",
        "document",
        "export",
        "mission",
        "follow_up",
        "sending_follow_up",
    ],
)
async def test_an_archived_project_with_unfinished_work_gets_its_worker(
    admission, kind
):
    # "Running work continues" when a project is archived, also after a restart.
    value = admission
    await _own_work(value, kind)
    await value.store.update(Engagement, "one", {"status": "archived"})
    for _pass in range(2):
        await value.automatic.reconcile()
    assert await _owner(value, "one") == ("retry-worker-0", 1)


@pytest.mark.parametrize("kind", ["document", "export", "mission"])
async def test_project_work_needs_no_open_chat_for_its_worker(admission, kind):
    value = admission
    await _own_work(value, kind, chat_archived=True)
    for _pass in range(2):
        await value.automatic.reconcile()
    assert await _owner(value, "one") == ("retry-worker-0", 1)


@pytest.mark.parametrize(
    "kind", ["paused_follow_up", "reviewed_follow_up", "sent_follow_up", "foreign_run"]
)
async def test_work_no_worker_moves_on_keeps_an_archived_project_idle(admission, kind):
    value = admission
    await _own_work(value, kind)
    await value.store.update(Engagement, "one", {"status": "archived"})
    for _pass in range(2):
        await value.automatic.reconcile()
    assert value.prepared == []


@pytest.mark.parametrize("kind", ["goal", "follow_up"])
async def test_work_of_an_archived_chat_wakes_no_project(admission, kind):
    # Core leaves such a goal alone; only a worker that is there anyway still
    # sends the follow-up.
    value = admission
    await _own_work(value, kind, chat_archived=True)
    for _pass in range(2):
        await value.automatic.reconcile()
    assert value.prepared == []


async def test_a_worker_with_unfinished_project_work_is_not_retired(admission):
    value = admission
    asked = []

    async def retire_idle(project_id):
        asked.append(project_id)

    value.automatic.supervisor.host.retire_idle_project = retire_idle
    value.automatic._idle_retirement["retry"] = True
    await _own_work(value, "document", chat_archived=True)
    for _pass in range(3):
        await value.automatic.reconcile()
    assert (await _owner(value, "one"))[0] == "retry-worker-0"
    assert asked == []
    (source,) = await value.store.find_entities(KnowledgeSource, {}, limit=1)
    await value.store.update(KnowledgeSource, source.id, {"status": "ready"})
    await value.automatic.reconcile()
    assert asked == ["one"]


async def _reconciled_archived(value):
    await value.store.update(Engagement, "one", {"status": "archived"})
    for _pass in range(2):
        await value.automatic.reconcile()
    return value.prepared


async def _add(value, *records):
    for record in records:
        await value.store.create(record)
    async with value.coordinator.database.session() as session:
        await value.coordinator.coordination._ensure_project(session, "one")


def _turn(chat, **changes):
    return ChatTurn(
        **{
            "engagement_id": "one",
            "session_id": chat.id,
            "provider_profile_id": "synthetic-provider",
            "model": "synthetic-model",
            **changes,
        }
    )


@pytest.mark.parametrize(
    "waiting", ["mission", "conversation", "goal", "follow_up", "subagent"]
)
async def test_work_that_waits_for_an_approval_starts_no_worker(admission, waiting):
    # The operator's decision starts the worker.
    value = admission
    if waiting in {"mission", "conversation"}:
        mode = {"supervisor_mode": "conversation"} if waiting != "mission" else {}
        await _add(
            value,
            AgentRun(
                engagement_id="one",
                objective="Synthetic",
                status="waiting_approval",
                metadata={"origin": "api", **mode},
            ),
        )
    else:
        await _own_work(value, "goal" if waiting == "subagent" else waiting)
        (chat,) = await value.store.find_entities(ChatSession, {}, limit=1)
        if waiting == "subagent":
            child = await _chat(value, "one")
            await _add(
                value,
                ChatSubagent(
                    engagement_id="one",
                    parent_session_id=chat.id,
                    parent_turn_id="synthetic-turn",
                    child_session_id=child.id,
                    name="child",
                    task="Synthetic",
                ),
            )
            chat = child
        await _add(value, _turn(chat, status="waiting_approval"))
    assert await _reconciled_archived(value) == []


async def test_a_harness_approval_that_ended_with_its_process_starts_the_worker(
    admission,
):
    # No decision can reach it; recovery ends the turn and continues the goal.
    value = admission
    await _own_work(value, "goal")
    (chat,) = await value.store.find_entities(ChatSession, {}, limit=1)
    await _add(
        value,
        HarnessTurn(
            engagement_id="one",
            harness_session_id="synthetic-session",
            origin="chat",
            chat_session_id=chat.id,
            chat_turn_id="synthetic-turn",
            status="waiting_approval",
            prompt="Synthetic",
        ),
    )
    assert await _reconciled_archived(value) == ["retry-worker-0"]


@pytest.mark.parametrize("backend", ["native", "harness"])
async def test_a_later_mission_starts_its_worker_when_it_is_due(admission, backend):
    value = admission
    run = AgentRun(
        engagement_id="one",
        objective="Synthetic",
        status="queued",
        backend=backend,
        harness_profile_id="synthetic-harness" if backend == "harness" else None,
        metadata={
            "origin": "api",
            "scheduled_for": (utc_now() + timedelta(days=30)).isoformat(),
        },
    )
    await _add(value, run)
    if backend == "harness":
        # Its stages are saved as queued turns together with the Mission.
        await _add(
            value,
            HarnessTurn(
                engagement_id="one",
                harness_session_id="synthetic-session",
                origin="mission",
                run_id=run.id,
                prompt="Synthetic",
            ),
        )
    assert await _reconciled_archived(value) == []
    async with value.coordinator.database.session() as session:
        # A worker that is there is not asked to stop: it would refuse.
        assert (await ProjectOwnWork().projects(session, 0)) == (set(), {"one"})
    due = {**run.metadata, "scheduled_for": utc_now().isoformat()}
    await value.store.update(AgentRun, run.id, {"metadata": due})
    await value.automatic.reconcile()
    assert value.prepared == ["retry-worker-0"]


@pytest.mark.parametrize("kind", ["goal", "document", "export", "mission", "follow_up"])
async def test_an_unreadable_record_starts_no_worker_and_is_read_once(
    admission, kind, monkeypatch
):
    # Every service skips it, so no worker would ever finish it.
    value = admission
    await _own_work(value, kind)
    model = {
        "goal": ChatGoal,
        "document": KnowledgeSource,
        "export": EngagementExport,
        "mission": AgentRun,
        "follow_up": ChatQueue,
    }[kind]
    (record,) = await value.store.find_entities(model, {}, limit=1)
    async with value.coordinator.database.session() as session:
        row = await session.get(EntityRow, record.id)
        row.payload = {**row.payload, "created_at": "not a time"}
    from nebula.v3 import runtime_own_work

    read = []
    readable = runtime_own_work.readable_entities
    monkeypatch.setattr(
        runtime_own_work,
        "readable_entities",
        lambda rows, model: read.extend(rows) or readable(rows, model),
    )
    assert await _reconciled_archived(value) == []
    assert [row.id for row in read] == [record.id]


async def test_a_recreated_queue_is_read_again(admission):
    value = admission
    await _own_work(value, "sent_follow_up")
    (queue,) = await value.store.find_entities(ChatQueue, {}, limit=1)
    own_work = ProjectOwnWork()

    async def starts():
        async with value.coordinator.database.session() as session:
            return (await own_work.projects(session, 0)).starts

    assert await starts() == set()
    await value.store.delete(ChatQueue, queue.id, expected_revision=queue.revision)
    await value.store.create(
        ChatQueue(
            id=queue.id,
            engagement_id="one",
            session_id=queue.session_id,
            items=[{"id": "b", "status": "queued"}],
        )
    )
    assert await starts() == {"one"}
    async with value.coordinator.database.session() as session:
        await session.delete(await session.get(EntityRow, queue.id))
    assert await starts() == set()
    assert own_work._known == {}


async def _follow_up_under_hold(value, scope):
    """A real queued follow-up of project ``one``, and the hold that stops it."""
    store = value.store
    profile = await store.create(_profile(local=True))

    async def chat(title, **changes):
        return await store.create(
            ChatSession(
                engagement_id="one",
                title=title,
                provider_profile_id=profile.id,
                model="model-a",
                **changes,
            )
        )

    top = await chat("Top")
    queued = top
    if scope in {"parent", "fork"}:
        # A hold covers the goal-child chats of its chat, never a fork of it.
        queued = await chat(
            "Below",
            parent_session_id=top.id,
            metadata=(
                {"delegated_from_session_id": top.id} if scope == "parent" else {}
            ),
        )
    provider = FakeProvider(profile.id, local=True)
    service = ChatService(store, provider_factory=lambda _: provider)
    queue = ChatQueueService(store, service, None)
    request = ChatCompletionRequest(
        provider_id=profile.id,
        engagement_id="one",
        session_id=queued.id,
        model="model-a",
        messages=[{"role": "user", "content": "Synthetic follow-up"}],
        include_knowledge=False,
        tools_enabled=False,
    )
    await queue.write(
        queued.id,
        QueueWrite(
            action="enqueue", expected_revision=0, idempotency_key="k", request=request
        ),
    )
    hold = await store.create(
        ProjectHold(
            engagement_id="one",
            session_id=None if scope == "project" else top.id,
            status="held",
            reason="Synthetic",
        )
    )
    async with value.coordinator.database.session() as session:
        await value.coordinator.coordination._ensure_project(session, "one")
    return service, queue, queued.id, hold


@pytest.mark.parametrize("scope", ["project", "chat", "parent"])
async def test_a_held_follow_up_waits_for_its_release_and_is_then_sent(
    admission, scope
):
    value = admission
    service, queue, chat_id, hold = await _follow_up_under_hold(value, scope)
    try:
        assert await _reconciled_archived(value) == []
        async with value.coordinator.database.session() as session:
            # A worker that is there may go: the hold keeps it from sending.
            assert await ProjectOwnWork().projects(session, 0) == (set(), set())
        [saved] = await queue.queues()
        await queue.step(saved)
        assert (await queue.get(chat_id)).items[0]["status"] == "queued"

        async def no_turn(*_args):
            raise AssertionError("nothing runs")

        await ProjectHoldService(
            value.store, stop_provider_turn=no_turn, stop_harness_turn=no_turn
        ).release("one", hold.id, HoldRelease(reason="Synthetic"))
        # The release alone brings the worker, which sends the follow-up.
        await value.automatic.reconcile()
        assert await _owner(value, "one") == ("retry-worker-0", 1)
        await queue.startup()
        for _wait in range(200):
            if (await queue.get(chat_id)).items[0]["status"] == "complete":
                break
            await asyncio.sleep(0.05)
        assert (await queue.get(chat_id)).items[0]["status"] == "complete"
        (turn,) = await value.store.find_entities(ChatTurn, {}, limit=2)
        assert (turn.session_id, turn.status) == (chat_id, "complete")
    finally:
        await queue.shutdown()
        await service.shutdown()


async def _release(value, hold):
    async def no_turn(*_args):
        raise AssertionError("nothing runs")

    await ProjectHoldService(
        value.store, stop_provider_turn=no_turn, stop_harness_turn=no_turn
    ).release("one", hold.id, HoldRelease(reason="Synthetic"))


@pytest.mark.parametrize("kind", ["mission", "harness_mission", "stopped_turn"])
@pytest.mark.parametrize("chat_archived", [True, False])
async def test_held_work_gets_its_worker_only_after_the_release(
    admission, kind, chat_archived
):
    value = admission
    hold = await value.store.create(
        ProjectHold(engagement_id="one", status="held", reason="Synthetic")
    )
    await _own_work(value, kind, chat_archived=chat_archived)
    assert await _reconciled_archived(value) == []
    async with value.coordinator.database.session() as session:
        assert await ProjectOwnWork().projects(session, 0) == (set(), set())
    await _release(value, hold)
    await value.automatic.reconcile()
    assert await _owner(value, "one") == ("retry-worker-0", 1)


@pytest.mark.parametrize("status", ["planning", "running"])
async def test_a_mission_already_running_counts_under_a_hold(admission, status):
    value = admission
    await value.store.create(
        ProjectHold(engagement_id="one", status="held", reason="Synthetic")
    )
    await _add(
        value,
        AgentRun(
            engagement_id="one",
            objective="Synthetic",
            status=status,
            metadata={"origin": "api"},
        ),
    )
    assert await _reconciled_archived(value) == ["retry-worker-0"]


@pytest.mark.parametrize(("backend", "starts"), [("native", False), ("harness", True)])
async def test_a_chat_hold_reaches_the_missions_that_ask_for_it(
    admission, backend, starts
):
    value = admission
    chat = await _chat(value, "one")
    other = await _chat(value, "one")
    await value.store.create(
        ProjectHold(
            engagement_id="one", session_id=chat.id, status="held", reason="Synthetic"
        )
    )

    def mission(session_id):
        return AgentRun(
            engagement_id="one",
            objective="Synthetic",
            status="queued",
            backend=backend,
            harness_profile_id="synthetic" if backend == "harness" else None,
            metadata={"origin": "api", "supervisor_chat_session_id": session_id},
        )

    await _add(value, mission(chat.id))
    assert await _reconciled_archived(value) == (["retry-worker-0"] if starts else [])
    if not starts:
        await _add(value, mission(other.id))
        await value.automatic.reconcile()
        assert value.prepared == ["retry-worker-0"]


async def test_a_held_response_of_a_subagent_waits_with_its_parent(admission):
    value = admission
    top = await _chat(value, "one")
    child = await value.store.create(
        ChatSession(
            engagement_id="one",
            title="Child",
            parent_session_id=top.id,
            provider_profile_id="synthetic-provider",
            model="synthetic-model",
            metadata={"subagent_id": "subagent"},
        )
    )
    hold = await value.store.create(
        ProjectHold(
            engagement_id="one", session_id=top.id, status="held", reason="Synthetic"
        )
    )
    turn = _turn(
        child,
        status="interrupted",
        error="Core stopped before this response completed",
        request_snapshot={"recovery": {"required": True, "cause": "core_restart"}},
    )
    subagent = ChatSubagent(
        engagement_id="one",
        parent_session_id=top.id,
        parent_turn_id="synthetic-turn",
        child_session_id=child.id,
        child_turn_id=turn.id,
        name="child",
        task="Synthetic",
    )
    await _add(value, turn, subagent)
    assert await _reconciled_archived(value) == []
    await _release(value, hold)
    await value.automatic.reconcile()
    assert value.prepared == ["retry-worker-0"]


@pytest.mark.parametrize(
    ("kind", "stops"),
    [("mission", True), ("started_mission", False), ("stopped_turn", True)],
)
async def test_held_work_keeps_a_worker_only_while_it_cannot_stop(
    admission, kind, stops
):
    value = admission
    asked = []

    async def retire_idle(project_id):
        asked.append(project_id)

    value.automatic.supervisor.host.retire_idle_project = retire_idle
    value.automatic._idle_retirement["retry"] = True
    await _own_work(value, kind, chat_archived=True)
    await _reconciled_archived(value)
    assert (await _owner(value, "one"))[0] == "retry-worker-0" and asked == []
    await value.store.create(
        ProjectHold(engagement_id="one", status="held", reason="Synthetic")
    )
    await value.automatic.reconcile()
    assert asked == (["one"] if stops else [])


async def test_a_hold_does_not_reach_a_fork_of_its_chat(admission):
    value = admission
    service, queue, _chat_id, _hold = await _follow_up_under_hold(value, "fork")
    assert await _reconciled_archived(value) == ["retry-worker-0"]
    await queue.shutdown()
    await service.shutdown()


async def test_a_held_follow_up_does_not_keep_an_idle_worker(admission):
    value = admission
    asked = []

    async def retire_idle(project_id):
        asked.append(project_id)

    value.automatic.supervisor.host.retire_idle_project = retire_idle
    value.automatic._idle_retirement["retry"] = True
    await _own_work(value, "follow_up")
    await _reconciled_archived(value)
    assert (await _owner(value, "one"))[0] == "retry-worker-0"
    (chat,) = await value.store.find_entities(ChatSession, {}, limit=1)
    await value.store.update(
        ChatSession,
        chat.id,
        {"metadata": {"archived_at": "2026-11-14T00:00:00+00:00"}},
        expected_revision=chat.revision,
    )
    await value.automatic.reconcile()
    # The worker would still send it, so it stays.
    assert asked == []
    await value.store.create(
        ProjectHold(engagement_id="one", status="held", reason="Synthetic")
    )
    await value.automatic.reconcile()
    assert asked == ["one"]


@pytest.mark.parametrize(
    ("parked_on", "starts"),
    [
        ("subagent", False),
        ("nested", False),
        ("any_ended", True),
        ("command", True),
        ("reply", True),
    ],
)
async def test_a_turn_parked_on_its_subagent_waits_like_it(
    admission, parked_on, starts
):
    # The subagent waits for an approval, so nothing moves until the operator
    # decides. A command ends without a decision, and its worker notices that.
    value = admission
    await _own_work(value, "goal")
    (top,) = await value.store.find_entities(ChatSession, {}, limit=1)
    ledger = ChatTurnLedger(value.coordinator.database)

    async def delegate(parent, wait):
        child = await _chat(value, "one")
        turn = _turn(parent, status="waiting_callback")
        subagent = ChatSubagent(
            engagement_id="one",
            parent_session_id=parent.id,
            parent_turn_id=turn.id,
            child_session_id=child.id,
            name="child",
            task="Synthetic",
        )
        await _add(value, turn, subagent)
        step = {"step": 0, "tool_call_id": "call", "name": "synthetic"}
        await ledger.append(turn.id, {**step, "status": "running"})
        await ledger.append(
            turn.id, {**step, "status": "waiting_callback", **wait(subagent.id)}
        )
        return child

    waits = {
        "any_ended": lambda one: {"subagent_wait": {"ids": [one, "x"], "mode": "any"}},
        "command": lambda _one: {"process_id": "synthetic-process"},
        "reply": lambda _one: {"subagent_wait": {"reply_to": "synthetic-question"}},
    }

    def waits_for_all(one):
        return {"subagent_wait": {"ids": [one], "mode": "all"}}

    child = await delegate(top, waits.get(parked_on, waits_for_all))
    if parked_on == "nested":
        child = await delegate(child, waits_for_all)
    await _add(value, _turn(child, status="waiting_approval"))
    assert await _reconciled_archived(value) == (["retry-worker-0"] if starts else [])
