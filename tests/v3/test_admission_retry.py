"""Project admission recovers from a transient worker-start failure on its own."""

import asyncio
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from nebula.v3 import runtime_auto_admission
from nebula.v3.database import (
    DeploymentHostRow,
    ProjectAdmissionHoldRow,
    ProjectHandoffRow,
    ProjectOwnershipRow,
    RuntimeProcessRow,
)
from nebula.v3.deployment_recovery import checkpoint as operation_checkpoint
from nebula.v3.domain import (
    AgentRun,
    ChatGoal,
    ChatQueue,
    ChatSession,
    ChatTurn,
    Engagement,
    EngagementExport,
    KnowledgeSource,
)
from nebula.v3.runtime_auto_admission import RuntimeAutoAdmission
from nebula.v3.runtime_coordination import (
    CoordinationConflict,
    OperationRejected,
    ProjectLease,
)
from nebula.v3.supervisor import RuntimeSupervisor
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
    elif kind in {"mission", "foreign_run"}:
        record = AgentRun(
            engagement_id="one",
            objective="Synthetic",
            status="queued",
            metadata={"origin": "api"} if kind == "mission" else {},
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
async def test_work_no_worker_moves_on_keeps_an_archived_project_idle(
    admission, kind
):
    value = admission
    await _own_work(value, kind)
    await value.store.update(Engagement, "one", {"status": "archived"})
    for _pass in range(2):
        await value.automatic.reconcile()
    assert value.prepared == []


@pytest.mark.parametrize("kind", ["goal", "follow_up"])
async def test_work_of_an_archived_chat_wakes_no_project(admission, kind):
    # Core moves neither on while their chat is archived.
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
