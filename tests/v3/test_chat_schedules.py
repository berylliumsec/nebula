from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.async_utils import drain_callback_tasks
from nebula.v3.chat import ChatService
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.chat_schedules import (
    ChatScheduleService,
    ScheduleCreate,
    ScheduleWrite,
)
from nebula.v3.domain import (
    ChatQueue,
    ChatSchedule,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    McpServerProfile,
    McpTransport,
    ProviderProfile,
    SshEnvironment,
    utc_now,
)
from nebula.v3.storage import NebulaStore
from tests.v3.test_chat import FakeProvider
import nebula.v3.chat as chat_module


async def test_schedule_skips_when_a_turn_is_still_active(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    profile = await store.create(
        ProviderProfile(
            id="provider",
            name="Provider",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
            metadata={"default_model": "model-a"},
        )
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Scheduled",
                provider_profile_id=profile.id,
                model="model-a",
            )
        )
    )
    goals = ChatGoalService(store)
    created = await goals.create(
        "session",
        GoalCreate(
            objective="Keep going", completion_criteria=["Scheduled work stays bounded"]
        ),
    )
    (
        await goals.write(
            "session", GoalWrite(expected_revision=created.revision, action="start")
        )
    )
    schedules = ChatScheduleService(store)
    schedule = await schedules.create("session", ScheduleCreate(interval_seconds=3600))
    (
        await store.update(
            type(schedule),
            schedule.id,
            {"next_run_at": utc_now() - timedelta(seconds=1)},
            expected_revision=schedule.revision,
        )
    )
    (
        await store.create(
            ChatTurn(
                id="active",
                engagement_id="project",
                session_id="session",
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.ROUTING,
                request_snapshot={"recovery": {"required": False}, "context_usage": {}},
            )
        )
    )
    monkeypatch.setattr(
        chat_module,
        "provider_from_profile",
        lambda _: FakeProvider(profile.id, local=True),
    )
    (await ChatService(store).fire_due_schedules())
    latest = await schedules.get("session")
    assert latest.last_status == "skipped"
    assert "still active" in (latest.skip_reason or "")


async def test_schedule_http_create_uses_json_body(tmp_path):
    store = NebulaStore(tmp_path / "schedule-http.db")
    (await store.create(Engagement(id="project", name="Project")))
    (
        await store.create(
            ProviderProfile(
                id="provider",
                name="Provider",
                provider_type="vllm",
                is_local=True,
                metadata={"default_model": "model-a"},
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Scheduled",
                provider_profile_id="provider",
                model="model-a",
            )
        )
    )
    client = TestClient(create_app(store, auth_token="test-token"))
    created = await client.post(
        "/api/v1/chat/sessions/session/schedule",
        headers={"Authorization": "Bearer test-token"},
        json={"interval_seconds": 3600},
    )
    assert created.status_code == 200, created.text
    assert created.json()["interval_seconds"] == 3600


async def _scheduled_session(store: NebulaStore, session_id: str = "session"):
    profile = await store.create(
        ProviderProfile(
            id="provider",
            name="Provider",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
            metadata={"default_model": "model-a"},
        )
    )
    (
        await store.create(
            ChatSession(
                id=session_id,
                engagement_id="project",
                title="Scheduled",
                provider_profile_id=profile.id,
                model="model-a",
            )
        )
    )
    schedules = ChatScheduleService(store)
    schedule = await schedules.create(session_id, ScheduleCreate(interval_seconds=3600))
    return await store.update(
        type(schedule),
        schedule.id,
        {"next_run_at": utc_now() - timedelta(seconds=1)},
        expected_revision=schedule.revision,
    )


async def test_deleting_a_conversation_removes_its_schedule(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    schedule = await _scheduled_session(store)

    (await store.delete_chat_session("session"))

    assert (await store.list_entities(type(schedule))) == []


async def test_orphaned_schedule_does_not_stop_the_scheduler(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    orphan = await _scheduled_session(store, "orphan")
    # A schedule row that outlived its conversation (older Core releases left it behind).
    (await store.delete(ChatSession, "orphan"))

    (await ChatService(store).fire_due_schedules())

    assert (await store.list_entities(type(orphan))) == []


async def test_schedule_without_its_provider_is_paused_not_fatal(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    schedule = await _scheduled_session(store)
    (await store.delete(ProviderProfile, "provider"))

    (await ChatService(store).fire_due_schedules())

    latest = await ChatScheduleService(store).get("session")
    assert latest.enabled is False
    assert latest.last_status == "skipped"
    assert "Provider was removed" in (latest.skip_reason or "")
    assert latest.revision == schedule.revision + 1


async def _running_goal(
    store: NebulaStore, session_id: str = "session", *, step_budget: int | None = None
):
    goals = ChatGoalService(store)
    created = await goals.create(
        session_id,
        GoalCreate(
            objective="Keep going",
            completion_criteria=["Bounded"],
            step_budget=step_budget,
        ),
    )
    return await goals.write(
        session_id, GoalWrite(expected_revision=created.revision, action="start")
    )


async def _fire_and_settle(service: ChatService) -> None:
    """Fire due schedules, then wait for the turns they dispatched."""

    await service.fire_due_schedules()
    while pending := [
        runtime.task
        for runtime in service._active_provider_turns.values()
        if runtime.task is not None and not runtime.task.done()
    ]:
        await asyncio.gather(*pending, return_exceptions=True)
    # The schedule records its outcome from an async done callback.
    await drain_callback_tasks()


async def test_due_schedule_runs_a_goal_turn(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    (await _scheduled_session(store))
    # One step, so the goal pauses instead of continuing after the occurrence.
    goal = await _running_goal(store, step_budget=1)
    provider = FakeProvider("provider", local=True)

    (await _fire_and_settle(ChatService(store, provider_factory=lambda _: provider)))

    latest = await ChatScheduleService(store).get("session")
    assert latest.last_status == "complete", latest.skip_reason
    turns = await store.list_entities(ChatTurn, engagement_id="project")
    assert [item.status for item in turns] == [ChatTurnStatus.COMPLETE]
    assert turns[0].goal_id == goal.id
    assert latest.last_turn_id == turns[0].id
    assert latest.skip_reason is None


async def test_scheduled_occurrence_reuses_the_conversation_tool_settings(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    (await _scheduled_session(store))
    (await _running_goal(store))
    for server_id, enabled in (("mcp-1", True), ("mcp-off", False)):
        (
            await store.create(
                McpServerProfile(
                    id=server_id,
                    name=server_id,
                    transport=McpTransport.STREAMABLE_HTTP,
                    url="http://127.0.0.1:1/mcp",
                    enabled=enabled,
                )
            )
        )
    (await store.create(SshEnvironment(id="ssh-1", alias="lab", enabled=True)))
    (
        await store.create(
            ChatTurn(
                id="manual",
                engagement_id="project",
                session_id="session",
                provider_profile_id="provider",
                model="model-a",
                status=ChatTurnStatus.COMPLETE,
                tools_enabled=True,
                request_snapshot={
                    "include_oci_tools": True,
                    # A server disabled since the last send is dropped, not fatal.
                    "mcp_server_ids": ["mcp-1", "mcp-off"],
                    # A host removed since the last send is dropped, not fatal.
                    "ssh_environment_snapshot": [
                        {"id": "ssh-1", "alias": "lab"},
                        {"id": "ssh-gone", "alias": "gone"},
                    ],
                    "allow_subagents": True,
                    "context_usage": {},
                },
            )
        )
    )
    service = ChatService(
        store, provider_factory=lambda _: FakeProvider("provider", local=True)
    )
    captured = []

    async def capture(request):
        captured.append(request)
        raise RuntimeError("stop before the provider")

    service.prepare_async = capture  # type: ignore[method-assign]

    (await service.fire_due_schedules())

    assert len(captured) == 1
    request = captured[0]
    assert request.tools_enabled is True
    assert request.mcp_server_ids == ["mcp-1"]
    assert request.ssh_environment_ids == ["ssh-1"]
    assert request.allow_subagents is True
    assert request.allow_cloud_tool_results is True


async def test_schedule_follows_the_conversation_model(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    schedule = await _scheduled_session(store)
    assert schedule.model == "model-a"
    # The operator picked another model in the conversation after scheduling it.
    session = await store.get(ChatSession, "session")
    (
        await store.update(
            ChatSession,
            "session",
            {"model": "model-b"},
            expected_revision=session.revision,
        )
    )
    (
        await store.update(
            ProviderProfile,
            "provider",
            {"model_allowlist": ["model-a", "model-b"]},
            expected_revision=(await store.get(ProviderProfile, "provider")).revision,
        )
    )
    (await _running_goal(store, step_budget=1))
    provider = FakeProvider("provider", local=True)
    provider.config = provider.config.model_copy(
        update={"model_allowlist": ["model-a", "model-b"]}
    )

    (await _fire_and_settle(ChatService(store, provider_factory=lambda _: provider)))

    latest = await ChatScheduleService(store).get("session")
    assert latest.last_status == "complete", latest.skip_reason
    assert latest.model == "model-b"
    turns = await store.list_entities(ChatTurn, engagement_id="project")
    assert [item.model for item in turns] == ["model-b"]


async def test_paused_goal_skip_names_the_resume_action(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    (await _scheduled_session(store))
    running = await _running_goal(store)
    (
        await ChatGoalService(store).write(
            "session", GoalWrite(expected_revision=running.revision, action="pause")
        )
    )

    (
        await ChatService(
            store, provider_factory=lambda _: FakeProvider("provider", local=True)
        ).fire_due_schedules()
    )

    latest = await ChatScheduleService(store).get("session")
    assert latest.last_status == "skipped"
    assert latest.skip_reason == "Goal is paused; scheduled work waits for Resume."


async def test_archiving_pauses_the_schedule_and_unarchiving_resumes_it(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    (await _scheduled_session(store))
    client = TestClient(create_app(store, auth_token="test-token"))
    headers = {"Authorization": "Bearer test-token"}

    archived = await client.patch(
        "/api/v1/chat-sessions/session", headers=headers, json={"archived": True}
    )
    assert archived.status_code == 200, archived.text
    paused = await ChatScheduleService(store).get("session")
    assert paused.enabled is False
    assert "archived" in (paused.skip_reason or "")

    unarchived = await client.patch(
        "/api/v1/chat-sessions/session", headers=headers, json={"archived": False}
    )
    assert unarchived.status_code == 200, unarchived.text
    resumed = await ChatScheduleService(store).get("session")
    assert resumed.enabled is True
    assert resumed.skip_reason is None
    assert resumed.next_run_at > utc_now()

    # A schedule the operator paused stays paused across archive and unarchive.
    (
        await ChatScheduleService(store).write(
            "session", ScheduleWrite(expected_revision=resumed.revision, enabled=False)
        )
    )
    for archived_state in (True, False):
        response = await client.patch(
            "/api/v1/chat-sessions/session",
            headers=headers,
            json={"archived": archived_state},
        )
        assert response.status_code == 200, response.text
        assert (await ChatScheduleService(store).get("session")).enabled is False


async def test_archived_conversation_never_runs_its_schedule(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    (await _scheduled_session(store))
    (await _running_goal(store))
    session = await store.get(ChatSession, "session")
    (
        await store.update(
            ChatSession,
            "session",
            {"metadata": {**session.metadata, "archived_at": utc_now().isoformat()}},
            expected_revision=session.revision,
        )
    )

    (
        await ChatService(
            store, provider_factory=lambda _: FakeProvider("provider", local=True)
        ).fire_due_schedules()
    )

    latest = await ChatScheduleService(store).get("session")
    assert latest.last_status == "skipped"
    assert "archived" in (latest.skip_reason or "")
    assert (await store.list_entities(ChatTurn, engagement_id="project")) == []


async def test_naive_next_run_at_is_rejected(tmp_path):
    with pytest.raises(ValidationError, match="timezone"):
        ChatSchedule(
            engagement_id="project",
            session_id="session",
            provider_profile_id="provider",
            model="model-a",
            interval_seconds=3600,
            next_run_at=datetime(2026, 9, 21, 9, 0),
        )
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    schedule = await _scheduled_session(store)
    client = TestClient(create_app(store, auth_token="test-token"))
    # Only the schedule service writes run times: no API route accepts one
    # from a client, so a naive value cannot reach the scheduler's tick.
    patched = await client.patch(
        f"/api/v1/chat-schedules/{schedule.id}",
        headers={"Authorization": "Bearer test-token"},
        json={"changes": {"next_run_at": "2026-09-21T09:00:00"}},
    )
    assert patched.status_code == 404, patched.text
    assert (
        await store.get(ChatSchedule, schedule.id)
    ).next_run_at == schedule.next_run_at


async def test_one_failing_schedule_does_not_stop_the_others(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    (await _scheduled_session(store, "broken"))
    (
        await store.create(
            ProviderProfile(
                id="provider-b",
                name="Provider B",
                provider_type="vllm",
                is_local=True,
                model_allowlist=["model-a"],
                metadata={"default_model": "model-a"},
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id="healthy",
                engagement_id="project",
                title="Healthy",
                provider_profile_id="provider-b",
                model="model-a",
            )
        )
    )
    schedules = ChatScheduleService(store)
    healthy = await schedules.create("healthy", ScheduleCreate(interval_seconds=3600))
    (
        await store.update(
            ChatSchedule,
            healthy.id,
            {"next_run_at": utc_now() - timedelta(seconds=1)},
            expected_revision=healthy.revision,
        )
    )
    original = ChatScheduleService.reconcile

    async def broken_reconcile(self, schedule):
        if schedule.session_id == "broken":
            raise RuntimeError("corrupt schedule row")
        return await original(self, schedule)

    monkeypatch.setattr(ChatScheduleService, "reconcile", broken_reconcile)
    (await store.delete(ProviderProfile, "provider-b"))

    (await ChatService(store).fire_due_schedules())

    paused = await schedules.get("healthy")
    assert paused.enabled is False
    assert "Provider was removed" in (paused.skip_reason or "")


class _GatedProvider(FakeProvider):
    """Answers a scheduled occurrence only once the test lets it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, request):
        if request.metadata.get("operation") != "conversation_naming":
            self.entered.set()
            await self.release.wait()
        return await super().complete(request)


async def test_a_scheduled_occurrence_streams_to_the_viewer_the_page_attaches(
    tmp_path, monkeypatch
):
    """The chat page follows turns Core starts by itself, schedules included.

    An occurrence is dispatched like goal auto-continue, so its frames stream
    to a viewer the page attaches from the session snapshot, and the schedule
    records how it settled.
    """

    import nebula.v3.api as api_module

    services: list[ChatService] = []

    class RecordedChatService(ChatService):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            services.append(self)

    monkeypatch.setattr(api_module, "ChatService", RecordedChatService)
    store = NebulaStore(tmp_path / "schedules.db")
    (await store.create(Engagement(id="project", name="Project")))
    (await _scheduled_session(store))
    # One step, so the goal pauses instead of continuing after the occurrence.
    (await _running_goal(store, step_budget=1))
    provider = _GatedProvider("provider", local=True)
    monkeypatch.setattr(chat_module, "provider_from_profile", lambda _: provider)
    auth = {"Authorization": "Bearer test-token"}

    async def entered():
        await asyncio.wait_for(provider.entered.wait(), 5)

    async with TestClient(create_app(store, auth_token="test-token")) as client:
        await services[0].fire_due_schedules()
        await entered()
        started = await ChatScheduleService(store).get("session")
        assert started.last_status == "started"
        turn_id = started.last_turn_id

        # What the page reads to decide to attach a viewer.
        state = await client.get("/api/v1/chat/sessions/session/state", headers=auth)
        assert state.status_code == 200, state.text
        snapshot = state.json()
        assert snapshot["turn_id"] == turn_id
        assert snapshot["busy"] is True
        assert snapshot["execution"] in {"queued", "running"}

        # The follow route attaches to this runtime (its gate) and streams the
        # frames it produces from here on.
        assert services[0].has_provider_turn_stream(turn_id)
        turn_task = services[0]._active_provider_turns[turn_id].task

        async def follow_while_it_runs():
            frames: list[dict] = []

            async def collect():
                async for _, payload in services[0].follow_provider_turn(turn_id):
                    frames.append(payload)

            follower = asyncio.create_task(collect())
            await asyncio.sleep(0)
            provider.release.set()
            await asyncio.wait_for(follower, 5)
            return frames

        frames = await follow_while_it_runs()

        types = [frame["type"] for frame in frames]
        assert types[0] == "queued" and "admitted" in types
        assert types[-1] == "done"
        assert frames[-1]["message"]["content"].startswith("Evidence-backed answer")
        assert {frame["epoch"] for frame in frames} == {frames[0]["epoch"]}
        # The schedule records its outcome from the turn task's async done
        # callback, after the stream's final frame.
        await asyncio.wait_for(asyncio.gather(turn_task, return_exceptions=True), 5)
        await drain_callback_tasks()
        assert (
            await ChatScheduleService(store).get("session")
        ).last_status == "complete"
        assert (await store.get(ChatTurn, turn_id)).status == ChatTurnStatus.COMPLETE


async def _due_goal(tmp_path):
    store = NebulaStore(tmp_path / "schedules.db")
    await store.create(Engagement(id="project", name="Project"))
    await _scheduled_session(store)
    await _running_goal(store, step_budget=1)
    provider = FakeProvider("provider", local=True)
    return store, ChatService(store, provider_factory=lambda _: provider)


async def test_a_schedule_waits_for_a_model_switch_that_needs_review(tmp_path):
    store, chat = await _due_goal(tmp_path)
    session = await store.get(ChatSession, "session")
    await store.update(
        ChatSession,
        session.id,
        {
            "metadata": {
                **session.metadata,
                "pending_runtime_switch": {"status": "needs_review", "binding": {}},
            }
        },
        expected_revision=session.revision,
    )

    await _fire_and_settle(chat)

    assert await store.list_entities(ChatTurn, engagement_id="project") == []
    latest = await ChatScheduleService(store).get("session")
    assert latest.last_status == "skipped"
    assert "switch needs review" in latest.skip_reason


async def test_a_schedule_follows_a_switch_applied_just_before_it_runs(
    tmp_path, monkeypatch
):
    store, chat = await _due_goal(tmp_path)

    async def settle(session_id, *, explicit=False):
        session = await store.get(ChatSession, session_id)
        if session.model == "model-b":
            return session
        return await store.update(
            ChatSession,
            session.id,
            {"model": "model-b"},
            expected_revision=session.revision,
        )

    requested = []

    async def prepare(request):
        requested.append(request.model)
        raise RuntimeError("the model is all this test reads")

    monkeypatch.setattr(chat.runtime_switcher, "settle", settle)
    monkeypatch.setattr(chat, "prepare_async", prepare)

    await _fire_and_settle(chat)

    assert requested == ["model-b"]
    assert (await ChatScheduleService(store).get("session")).model == "model-b"


@pytest.mark.parametrize("state", ["waiting", "paused", "behind review"])
async def test_a_waiting_follow_up_goes_before_a_scheduled_run(tmp_path, state):
    store, chat = await _due_goal(tmp_path)
    await store.create(
        ChatQueue(
            id="chat-queue-session",
            engagement_id="project",
            session_id="session",
            paused=state == "paused",
            items=[
                *(
                    [{"id": "first", "status": "needs_review"}]
                    if state == "behind review"
                    else []
                ),
                {"id": "follow-up", "status": "queued"},
            ],
        )
    )

    await _fire_and_settle(chat)

    latest = await ChatScheduleService(store).get("session")
    turns = await store.list_entities(ChatTurn, engagement_id="project")
    if state != "waiting":
        # Nothing sends these messages by itself; the schedule does not wait.
        assert len(turns) == 1
    else:
        assert turns == [] and latest.last_status is None
        assert latest.next_run_at <= utc_now()


async def test_an_edit_does_not_lose_a_scheduled_runs_outcome(tmp_path, monkeypatch):
    store, chat = await _due_goal(tmp_path)
    schedules = ChatScheduleService(store)
    schedule = await schedules.get("session")
    await schedules.record_run(schedule, turn_id="turn", status="started")
    get, edited = store.get, []

    async def racing(model, entity_id, *args, **kwargs):
        found = await get(model, entity_id, *args, **kwargs)
        if model is ChatSchedule and not edited:
            edited.append(1)
            await store.update(
                ChatSchedule,
                entity_id,
                {"enabled": False},
                expected_revision=found.revision,
            )
        return found

    monkeypatch.setattr(store, "get", racing)
    await schedules.record_outcome(schedule.id, turn_id="turn", status="complete")

    latest = await schedules.get("session")
    assert latest.last_status == "complete" and latest.enabled is False


@pytest.mark.parametrize("lost", ["record_failed", "core_stopped", "core_stopped_late"])
async def test_a_started_occurrence_is_recorded_not_reported_as_skipped(
    tmp_path, monkeypatch, lost
):
    """Its turn is saved before its schedule: what comes between loses only that."""
    store, _chat = await _due_goal(tmp_path)
    schedules = ChatScheduleService(store)
    provider = _GatedProvider("provider", local=True)
    chat = ChatService(store, provider_factory=lambda _: provider, worker_id="old")
    reached, ended = asyncio.Event(), asyncio.Event()

    async def record_run(*_args, **_kwargs):
        if lost == "record_failed":
            raise RuntimeError("the database connection closed")
        reached.set()
        await ended.wait()
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(ChatScheduleService, "record_run", record_run)
        if lost == "record_failed":
            await chat.fire_due_schedules()
            await asyncio.wait_for(provider.entered.wait(), 20)
        else:
            tick = asyncio.create_task(chat.fire_due_schedules())
            await asyncio.wait_for(reached.wait(), 20)
            await asyncio.wait_for(provider.entered.wait(), 20)
    (turn,) = await store.list_entities(ChatTurn)
    assert (await schedules.get("session")).last_status is None

    after = chat
    if lost != "record_failed":
        answering = FakeProvider("provider", local=True)
        after = ChatService(
            store, provider_factory=lambda _: answering, worker_id="new"
        )
        await after.startup()
        await after.resume_turns_stopped_by_core()
        if lost == "core_stopped_late":
            async with asyncio.timeout(20):
                while (
                    await store.get(ChatTurn, turn.id)
                ).status != ChatTurnStatus.COMPLETE:
                    await asyncio.sleep(0.02)
    await after.fire_due_schedules()
    latest = await schedules.get("session")
    assert latest.last_turn_id == turn.id
    assert latest.last_status in {"started", "complete"}, latest.skip_reason
    assert latest.skip_reason is None and latest.next_run_at > utc_now()

    provider.release.set()
    await _fire_and_settle(after)
    await after.fire_due_schedules()
    assert (await schedules.get("session")).last_status == "complete"
    assert len(await store.list_entities(ChatTurn)) == 1
    if lost != "record_failed":
        ended.set()
        await asyncio.gather(tick, return_exceptions=True)
        await after.shutdown()
    await chat.shutdown()


async def test_a_run_whose_end_nothing_recorded_is_settled_later(tmp_path):
    """It ended before its start was saved, or while Core was restarting."""
    store, chat = await _due_goal(tmp_path)
    schedules = ChatScheduleService(store)
    turn = await store.create(
        ChatTurn(
            engagement_id="project",
            session_id="session",
            provider_profile_id="provider",
            model="model-a",
            status=ChatTurnStatus.ROUTING,
        )
    )
    await schedules.record_run(
        await schedules.get("session"), turn_id=turn.id, status="started"
    )

    await chat.fire_due_schedules()
    assert (await schedules.get("session")).last_status == "started"
    await store.update(
        ChatTurn,
        turn.id,
        {"status": ChatTurnStatus.FAILED},
        expected_revision=turn.revision,
    )
    await chat.fire_due_schedules()

    assert (await schedules.get("session")).last_status == "failed"


pytestmark = pytest.mark.anyio
