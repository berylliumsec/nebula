"""Supervisor notes and mid-turn delivery of goal changes."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

import nebula.v3.chat as chat_module
from nebula.v3.chat import ChatCompletionRequest, ChatService, _goal_progress_block
from nebula.v3.chat_goal_addenda import (
    ADDENDUM_HEADING,
    NOTE_RELEASES_KEY,
    PRUNED_NOTES_KEY,
    STEP_INTERRUPTED,
    active_supervisor_notes,
    delivered_notes,
    guidance_addendum,
    GoalAddenda,
    mark_notes_delivered,
    progress_notes,
    GOAL_READ_TOOL_NAME,
    SEEN_KEY,
    goal_guidance_text,
    read_goal_page,
)
from nebula.v3.butler_board import (
    BoardGoal,
    _goal_status_line,
    butler_board_router,
)
from nebula.v3.butler_note_release import retire_released_notes
from nebula.v3.butler_review_gating import butler_steered
from nebula.v3.chat_goals import (
    ChatGoalService,
    GoalBlockReasonEdit,
    GoalCreate,
    GoalNoteCreate,
    GoalNoteEdit,
    GoalUpdate,
    GoalWrite,
    goals_router,
)
from nebula.v3.domain import (
    GOAL_SUPERVISOR_NOTE_LIMIT,
    GOAL_SUPERVISOR_NOTE_RESERVE,
    OPERATOR_BLOCK_REASON_KEY,
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessSession,
    HarnessTurn,
    HarnessTurnOrigin,
    ProviderProfile,
)
from nebula.v3.harnesses import HarnessRuntimeService, HarnessStateError
from nebula.v3.providers import ModelRequest, ModelResponse, ToolChoice
from nebula.v3.runtime_routes import command_lane
from nebula.v3.storage import ConflictError, NebulaStore, NotFoundError
from nebula.v3.tool_results import model_result_bytes
from tests.v3.test_chat import FakeProvider, _admitted_stream


# Room for every step: a full context folds delivered steps away.
WIDE_MODEL = {
    "model_descriptors": [
        {
            "id": "model",
            "context_window": 100_000,
            "route_limits_verified": True,
            "route_limits": [
                {
                    "provider_name": "wide",
                    "context_window": 100_000,
                    "max_input_tokens": 90_000,
                    "max_output_tokens": 2_000,
                    "supported_parameters": ["tools", "tool_choice"],
                }
            ],
        }
    ]
}


async def _setup(tmp_path, *, backend: ChatBackend = ChatBackend.PROVIDER):
    store = NebulaStore(tmp_path / "goals.db")
    await store.create(Engagement(id="project", name="Project"))
    provider = await store.create(
        ProviderProfile(id="provider", name="Provider", provider_type="openrouter")
    )
    await store.create(
        ChatSession(
            id="session",
            engagement_id="project",
            title="Goal chat",
            **(
                {"provider_profile_id": provider.id, "model": "model"}
                if backend == ChatBackend.PROVIDER
                else {
                    "backend": ChatBackend.HARNESS,
                    "harness_profile_id": "harness",
                    "harness_session_id": "harness-session",
                    "model": "model",
                }
            ),
        )
    )
    return store


async def _running(goals: ChatGoalService) -> ChatGoal:
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Audit the parser",
            completion_criteria=["Report every crash"],
            plan=["Fuzz", "Triage"],
        ),
    )
    return await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )


async def test_notes_append_render_and_refuse_past_the_cap(tmp_path):
    store = await _setup(tmp_path)
    goals = ChatGoalService(store)
    running = await _running(goals)
    assert running.guidance_revision == 0

    with pytest.raises(ValidationError):
        GoalNoteCreate(text="   ")
    with pytest.raises(ValidationError):
        GoalNoteCreate(text="x" * 4_001)

    result = await goals.add_note(
        "session", GoalNoteCreate(text="  Prioritize the heap crash.  ")
    )
    # Nothing is running a turn, so the agent hears it at the next turn.
    assert result.delivery == "next_turn"
    goal = result.goal
    assert [note.text for note in goal.supervisor_notes] == [
        "Prioritize the heap crash."
    ]
    assert goal.supervisor_notes[0].author == "operator"
    assert goal.guidance_revision == 1
    assert goal.guidance_changes[-1].note_id == result.note_id

    # Notes ride on the turn's progress block, not the cached instructions.
    progress = _goal_progress_block(goal)
    assert "Prioritize the heap crash." in progress
    assert "Prioritize the heap crash." not in chat_module._goal_instructions(goal)
    assert "Prioritize the heap crash." in goal_guidance_text(goal)

    ordinary = GOAL_SUPERVISOR_NOTE_LIMIT - GOAL_SUPERVISOR_NOTE_RESERVE
    for index in range(ordinary - 1):
        await goals.add_note(
            "session", GoalNoteCreate(text=f"note {index} " + "é" * 300)
        )
    with pytest.raises(ConflictError, match="already has 48 active supervisor"):
        await goals.add_note("session", GoalNoteCreate(text="one too many"))
    # The reserved slots take independent-review verdicts, never guidance.
    for index in range(GOAL_SUPERVISOR_NOTE_RESERVE):
        await goals.add_note(
            "session",
            GoalNoteCreate(
                text=f"verdict {index}", author="butler", purpose="independent_review"
            ),
        )
    with pytest.raises(ConflictError, match="already has 50 active supervisor"):
        await goals.add_note(
            "session",
            GoalNoteCreate(
                text="verdict", author="butler", purpose="independent_review"
            ),
        )
    full = await goals.get("session")
    assert len(full.supervisor_notes) == GOAL_SUPERVISOR_NOTE_LIMIT
    # The delivery log stays bounded however many changes there were.
    assert len(full.guidance_changes) == 20

    removed = await goals.remove_note("session", result.note_id)
    assert result.note_id not in {note.id for note in removed.goal.supervisor_notes}
    assert "withdrawn" in removed.goal.guidance_changes[-1].summary
    with pytest.raises(NotFoundError):
        await goals.remove_note("session", result.note_id)

    # Every page of a full goal fits the model-delivery bound.
    goal = await goals.get("session")
    offset, pages = 0, 0
    while True:
        page = read_goal_page(goal, offset)
        assert model_result_bytes(page) <= 8 * 1024
        pages += 1
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
    assert pages > 1

    await goals.write(
        "session",
        GoalWrite(expected_revision=goal.revision, action="cancel"),
    )
    with pytest.raises(ConflictError, match="cannot take supervisor notes"):
        await goals.add_note("session", GoalNoteCreate(text="too late"))


async def test_add_note_archives_legacy_retired_notes_but_keeps_active_ones(tmp_path):
    store = await _setup(tmp_path)
    goals = ChatGoalService(store)
    await _running(goals)
    ordinary = GOAL_SUPERVISOR_NOTE_LIMIT - GOAL_SUPERVISOR_NOTE_RESERVE
    ids = [
        (await goals.add_note("session", GoalNoteCreate(text=f"note {index}"))).note_id
        for index in range(ordinary)
    ]
    # Core retired three notes (their release conditions held).
    retired = [ids[3], ids[1], ids[7]]
    goal = await goals.get("session")
    await store.update(
        ChatGoal,
        goal.id,
        {
            "metadata": {
                **goal.metadata,
                NOTE_RELEASES_KEY: {
                    note_id: {"retired_at": "2026-12-09T00:00:00+00:00"}
                    for note_id in retired
                },
            }
        },
        expected_revision=goal.revision,
    )

    result = await goals.add_note("session", GoalNoteCreate(text="new guidance"))
    assert result.pruned_note_ids == sorted(retired)
    goal = result.goal
    assert len(goal.supervisor_notes) == ordinary - 2
    assert goal.supervisor_notes[-1].text == "new guidance"
    assert goal.guidance_changes[-1].note_id == result.note_id
    archive = goal.metadata[PRUNED_NOTES_KEY]
    assert [entry["id"] for entry in archive] == [ids[1], ids[3], ids[7]]
    assert archive[0]["text"] == "note 1"
    assert archive[0]["pruned_at"]

    verdict = await goals.add_note(
        "session",
        GoalNoteCreate(text="REJECT", author="butler", purpose="independent_review"),
    )
    assert verdict.pruned_note_ids == []
    goal = (await goals.add_note("session", GoalNoteCreate(text="a"))).goal
    assert len(active_supervisor_notes(goal)) == len(goal.supervisor_notes)
    before = [note.id for note in goal.supervisor_notes]
    with pytest.raises(ConflictError, match="active supervisor notes"):
        await goals.add_note("session", GoalNoteCreate(text="one too many"))
    assert [note.id for note in (await goals.get("session")).supervisor_notes] == (
        before
    )


async def test_one_off_notes_leave_after_a_completed_turn_heard_them(tmp_path):
    store = await _setup(tmp_path)
    goals = ChatGoalService(store)
    await _running(goals)
    once = await goals.add_note(
        "session", GoalNoteCreate(text="Try X", author="butler")
    )
    kept = await goals.add_note(
        "session", GoalNoteCreate(text="Never Y", standing=True)
    )

    async def hear(turn_id: str, status: ChatTurnStatus) -> ChatGoal:
        goal = await goals.get("session")
        await store.create(
            ChatTurn(
                id=turn_id,
                engagement_id="project",
                session_id="session",
                goal_id=goal.id,
                provider_profile_id="provider",
                model="model",
                status=status,
            )
        )
        ids = {note.id for note in progress_notes(goal)}
        goal = await store.update(
            ChatGoal,
            goal.id,
            mark_notes_delivered(goal, ids, turn_id),
            expected_revision=goal.revision,
        )
        return await retire_released_notes(store, goal)

    # A stopped turn does not count; the next turn hears the note again.
    goal = await hear("stopped", ChatTurnStatus.INTERRUPTED)
    assert [note.id for note in goal.supervisor_notes] == [once.note_id, kept.note_id]
    revision = goal.guidance_revision
    goal = await hear("done", ChatTurnStatus.COMPLETE)
    assert [note.id for note in goal.supervisor_notes] == [kept.note_id]
    assert goal.guidance_revision == revision
    assert [note.text for note in delivered_notes(goal)] == ["Try X"]
    assert "Try X" not in _goal_progress_block(goal)
    assert "Try X" in goal_guidance_text(goal)
    assert butler_steered(goal.model_copy(update={"guidance_changes": []}))

    # A full list gives up its oldest given one-off note, never an unheard one.
    ordinary = GOAL_SUPERVISOR_NOTE_LIMIT - GOAL_SUPERVISOR_NOTE_RESERVE
    given = await goals.add_note("session", GoalNoteCreate(text="given"))
    await hear("running", ChatTurnStatus.ROUTING)
    for index in range(ordinary - 2):
        await goals.add_note("session", GoalNoteCreate(text=f"note {index}"))
    result = await goals.add_note("session", GoalNoteCreate(text="fits"))
    assert result.pruned_note_ids == [given.note_id]
    with pytest.raises(ConflictError, match="active supervisor"):
        await goals.add_note("session", GoalNoteCreate(text="one too many"))


async def test_a_mid_turn_delivery_marks_the_note_as_heard(tmp_path):
    store = await _setup(tmp_path)
    goals = ChatGoalService(store)
    running = await _running(goals)
    turn = await store.create(
        ChatTurn(
            engagement_id="project",
            session_id="session",
            goal_id=running.id,
            provider_profile_id="provider",
            model="model",
            request_snapshot={SEEN_KEY: {"guidance_revision": 0}},
        )
    )
    await goals.add_note("session", GoalNoteCreate(text="Skip the CLI."))

    async def history(_turn: ChatTurn) -> list:
        return []

    addenda = GoalAddenda(store, history, sources=[guidance_addendum])
    delivery = await addenda.routing_delivery(turn, {GOAL_READ_TOOL_NAME})
    assert delivery is not None and "Skip the CLI." in delivery[1]["addendum"]
    # A full context folded the delivered step away: the model never read it.
    await addenda.mark_heard(turn, ["checkpoint: goal.read complete"])
    [note] = (await goals.get("session")).supervisor_notes
    assert note.delivered_turn_id is None
    await addenda.mark_heard(turn, [json.dumps(delivery[1])])
    [note] = (await goals.get("session")).supervisor_notes
    assert note.delivered_turn_id == turn.id


async def test_only_running_goal_edits_record_a_guidance_change(tmp_path):
    store = await _setup(tmp_path)
    goals = ChatGoalService(store)
    draft = await goals.create(
        "session",
        GoalCreate(objective="Draft", completion_criteria=["One"]),
    )
    edited = await goals.update(
        "session",
        GoalUpdate(
            expected_revision=draft.revision,
            objective="Draft edited",
            completion_criteria=["One"],
        ),
    )
    assert edited.guidance_revision == 0
    running = await goals.write(
        "session", GoalWrite(expected_revision=edited.revision, action="start")
    )
    # A limit-only edit changes no guidance.
    limits = await goals.update(
        "session",
        GoalUpdate(
            expected_revision=running.revision,
            objective=running.objective,
            completion_criteria=running.completion_criteria,
            step_budget=9,
        ),
    )
    assert limits.guidance_revision == 0
    changed = await goals.update(
        "session",
        GoalUpdate(
            expected_revision=limits.revision,
            objective="Draft edited\nAlso cover the CLI.",
            completion_criteria=["One", "Two"],
            plan=["Start"],
        ),
    )
    assert changed.guidance_revision == 1
    summary = changed.guidance_changes[-1].summary
    assert "Objective extended:\nAlso cover the CLI." in summary
    assert "+ Two" in summary
    assert "Plan changed:\n+ Start" in summary


async def test_running_provider_turn_hears_a_note_once_before_its_next_step(
    tmp_path, monkeypatch
):
    store = await _setup(tmp_path)
    goals = ChatGoalService(store)
    running = await _running(goals)

    def addenda(request: ModelRequest) -> int:
        return json.dumps(request.model_dump(mode="json")).count(ADDENDUM_HEADING)

    class SupervisedProvider(FakeProvider):
        routing_calls = 0

        async def complete(self, request: ModelRequest) -> ModelResponse:
            if request.metadata.get("operation"):
                return await super().complete(request)
            self.requests.append(request)
            if request.tool_choice == ToolChoice.NONE:
                return ModelResponse(
                    provider_id=self.config.id,
                    model="model",
                    text="Still auditing.",
                    finish_reason="stop",
                )
            self.routing_calls += 1
            assert GOAL_READ_TOOL_NAME in {tool.name for tool in request.tools}
            if self.routing_calls == 1:
                assert addenda(request) == 0
                # The operator adds a note while the turn works.
                await goals.add_note(
                    "session", GoalNoteCreate(text="Skip the CLI; focus on the heap.")
                )
            elif self.routing_calls == 2:
                assert addenda(request) == 1
                assert "Skip the CLI; focus on the heap." in json.dumps(
                    request.model_dump(mode="json")
                )
            else:
                # Delivered once: the addendum stays in the history but is
                # not added again.
                assert addenda(request) == 1
                return ModelResponse(
                    provider_id=self.config.id,
                    model="model",
                    text="Focusing on the heap now.",
                    finish_reason="stop",
                )
            return ModelResponse(
                provider_id=self.config.id,
                model="model",
                tool_calls=[
                    {
                        "id": f"read-{self.routing_calls}",
                        "name": GOAL_READ_TOOL_NAME,
                        "arguments": {},
                    }
                ],
                finish_reason="tool_calls",
            )

    async def scenario() -> None:
        profile = await store.get(ProviderProfile, "provider")
        capabilities = profile.capabilities.model_dump(mode="python")
        capabilities["tool_calling"] = True
        await store.update(
            ProviderProfile,
            profile.id,
            {
                "capabilities": capabilities,
                "capability_verifications": {
                    "model": {"model": "model", "status": "verified"}
                },
                "metadata": {**profile.metadata, **WIDE_MODEL},
            },
        )
        provider = SupervisedProvider("provider", local=True)
        provider.config.default_model = "model"
        provider.config.model_allowlist = ["model"]
        provider.config.capabilities.tools = True
        provider.config.capabilities.strict_tools = True
        monkeypatch.setattr(chat_module, "provider_from_profile", lambda _: provider)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        chat = ChatService(store, workspace_resolver=lambda _: workspace)
        prepared = await chat.prepare_async(
            ChatCompletionRequest(
                provider_id="provider",
                engagement_id="project",
                session_id="session",
                goal_id=running.id,
                messages=[{"role": "user", "content": "Keep auditing"}],
                include_knowledge=False,
                stream=True,
            )
        )
        assert prepared.turn.request_snapshot[SEEN_KEY] == {"guidance_revision": 0}
        async for _ in _admitted_stream(chat, prepared):
            pass
        assert provider.routing_calls == 3
        turn = await store.get(ChatTurn, prepared.turn.id)
        assert turn.status == ChatTurnStatus.COMPLETE
        # The completed turn heard the one-off note, so Core archives it.
        goal = await store.get(ChatGoal, running.id)
        assert goal.supervisor_notes[0].delivered_turn_id == turn.id
        goal = await retire_released_notes(store, goal)
        assert goal.supervisor_notes == []
        assert "focus on the heap" in goal_guidance_text(goal)
        history = await chat.turn_ledger.history(turn)
        delivered = [entry for entry in history if entry.get("delivered_by_core")]
        assert [entry["name"] for entry in delivered] == [GOAL_READ_TOOL_NAME]
        assert delivered[0][SEEN_KEY] == {"guidance_revision": 1}
        await chat.shutdown()

    await scenario()
    await asyncio.sleep(0)


@pytest.mark.parametrize("step", ["model", "tool", "parallel"])
async def test_a_butler_note_interrupts_a_provider_turns_step(
    tmp_path, monkeypatch, step
):
    store = await _setup(tmp_path)
    (tmp_path / "workspace").mkdir()
    started, stopped = asyncio.Event(), []

    async def hang(what: str) -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append(what)

    def two_calls() -> ModelResponse:
        return ModelResponse(
            provider_id="provider",
            model="model",
            tool_calls=[
                {
                    "id": f"list-{index}",
                    "name": "credentials.list",
                    "arguments": {},
                }
                for index in range(2)
            ],
            finish_reason="tool_calls",
        )

    class Provider(FakeProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            if request.metadata.get("operation"):
                return await super().complete(request)
            self.requests.append(request)
            if len(self.requests) == 1:
                if step != "model":
                    return two_calls()
                await hang("model")
            return ModelResponse(
                provider_id="provider",
                model="model",
                text="On host two now.",
                finish_reason="stop",
            )

    profile = await store.get(ProviderProfile, "provider")
    await store.update(
        ProviderProfile,
        profile.id,
        {
            "capabilities": {
                **profile.capabilities.model_dump(mode="python"),
                "tool_calling": True,
            },
            "capability_verifications": {
                "model": {"model": "model", "status": "verified"}
            },
            "metadata": {**profile.metadata, **WIDE_MODEL},
        },
    )
    provider = Provider("provider", local=True)
    provider.config.default_model = "model"
    provider.config.model_allowlist = ["model"]
    provider.config.capabilities.tools = True
    provider.config.capabilities.strict_tools = True
    monkeypatch.setattr(chat_module, "provider_from_profile", lambda _: provider)
    chat = ChatService(store, workspace_resolver=lambda _: tmp_path / "workspace")
    goals = ChatGoalService(store, interrupt_provider_step=chat.interrupt_goal_step)
    running = await _running(goals)
    prepared = await chat.prepare_async(
        ChatCompletionRequest(
            provider_id="provider",
            engagement_id="project",
            session_id="session",
            goal_id=running.id,
            messages=[{"role": "user", "content": "Keep auditing"}],
            include_knowledge=False,
            stream=True,
        )
    )

    async def slow_tool(*_args, **_kwargs):
        await hang("tool")

    monkeypatch.setattr(chat, "_invoke_tool_broker", slow_tool)
    monkeypatch.setattr(
        chat,
        "_parallel_safe_wave",
        lambda batch, *_: list(batch) if step == "parallel" else [],
    )
    chat._active_provider_turns[prepared.turn.id] = chat_module._ActiveProviderTurn()

    async def consume() -> None:
        async for _ in _admitted_stream(chat, prepared):
            pass

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), 20)
    # The operator's own note waits for the step to end.
    await goals.add_note("session", GoalNoteCreate(text="Mine."))
    await asyncio.sleep(0.05)
    assert not stopped
    result = await goals.add_note(
        "session", GoalNoteCreate(text="Use host two.", author="butler")
    )
    assert result.delivery == "next_step"
    await asyncio.wait_for(consumer, 20)

    assert stopped == {"model": ["model"], "tool": ["tool"]}.get(step, ["tool"] * 2)
    # The same turn went on, and its next request carried both notes.
    routed = [item for item in provider.requests if not item.metadata.get("operation")]
    assert len(routed) == 2
    sent = json.dumps(routed[1].model_dump(mode="json"))
    assert "Use host two." in sent and "Mine." in sent
    turn = await store.get(ChatTurn, prepared.turn.id)
    assert turn.status == ChatTurnStatus.COMPLETE
    assert (await goals.get("session")).status == ChatGoalStatus.RUNNING
    cut = [
        entry
        for entry in await chat.turn_ledger.history(turn)
        if entry["name"] == "credentials.list"
    ]
    # One at a time, the call queued behind the interrupted one never ran.
    assert len(cut) == {"model": 0, "tool": 1}.get(step, 2)
    for entry in cut:
        assert entry["status"] == "failed"
        assert "supervisor note interrupted" in entry["provider_result"]
    assert not chat._step_interrupts and not chat._step_tasks
    await chat.shutdown()


async def test_running_harness_turn_is_steered_and_grok_falls_back(tmp_path):
    store = await _setup(tmp_path, backend=ChatBackend.HARNESS)
    steered: list[tuple[str, str]] = []
    harness = SimpleNamespace(
        steer_goal_addendum=None,
    )

    async def steer(chat_session_id: str, text: str) -> bool:
        steered.append((chat_session_id, text))
        return True

    harness.steer_goal_addendum = steer
    goals = ChatGoalService(store, harness)  # type: ignore[arg-type]
    running = await _running(goals)
    assert running.status == ChatGoalStatus.RUNNING

    result = await goals.add_note("session", GoalNoteCreate(text="Stop fuzzing."))
    assert result.delivery == "running_turn"
    assert steered[-1][0] == "session"
    assert steered[-1][1].startswith(ADDENDUM_HEADING)
    assert "Stop fuzzing." in steered[-1][1]

    goal = await goals.get("session")
    await goals.update(
        "session",
        GoalUpdate(
            expected_revision=goal.revision,
            objective=goal.objective,
            completion_criteria=[*goal.completion_criteria, "Write a patch"],
            plan=goal.plan,
        ),
    )
    assert "+ Write a patch" in steered[-1][1]

    # A harness that cannot take input mid-turn (Grok) reads the changed
    # goal at its next turn instead.
    async def cannot_steer(chat_session_id: str, text: str) -> bool:
        return False

    harness.steer_goal_addendum = cannot_steer
    fallback = await goals.add_note("session", GoalNoteCreate(text="Later."))
    assert fallback.delivery == "next_turn"


async def test_harness_runtime_reports_a_harness_that_cannot_be_steered(tmp_path):
    store = await _setup(tmp_path, backend=ChatBackend.HARNESS)
    turn = await store.create(
        HarnessTurn(
            engagement_id="project",
            harness_session_id="harness-session",
            origin=HarnessTurnOrigin.CHAT,
            chat_session_id="session",
            chat_turn_id="chat-turn",
            prompt="Work",
        )
    )
    runtime = HarnessRuntimeService.__new__(HarnessRuntimeService)
    runtime.store = store
    runtime._active = {"harness-session": SimpleNamespace(turn_id=turn.id)}
    calls: list[dict] = []

    async def steer_turn(turn_id, text, **kwargs):
        calls.append({"turn_id": turn_id, "text": text, **kwargs})
        if len(calls) > 1:
            raise HarnessStateError("Grok ACP does not advertise turn steering")

    runtime.steer_turn = steer_turn  # type: ignore[method-assign]
    assert await runtime.steer_goal_addendum("session", "change") is True
    assert calls[0]["turn_id"] == turn.id
    assert calls[0]["title"] == "Supervisor addendum"
    assert await runtime.steer_goal_addendum("session", "change") is False
    assert await runtime.steer_goal_addendum("other-session", "change") is False


async def test_only_a_butler_note_interrupts_the_running_step(tmp_path):
    store = await _setup(tmp_path, backend=ChatBackend.HARNESS)
    turn = await store.create(
        HarnessTurn(
            engagement_id="project",
            harness_session_id="harness-session",
            origin=HarnessTurnOrigin.CHAT,
            chat_session_id="session",
            chat_turn_id="chat-turn",
            prompt="Work",
        )
    )
    heard: list[tuple[str, str]] = []

    class Connection:
        async def steer(self, text: str) -> None:
            heard.append(("steer", text))

        async def steer_now(self, text: str) -> None:
            heard.append(("now", text))

    active = SimpleNamespace(turn_id=turn.id, connection=Connection(), interruptions=0)
    runtime = HarnessRuntimeService.__new__(HarnessRuntimeService)
    runtime.store = store
    runtime.agent_messages = None
    runtime._active = {"harness-session": active}  # type: ignore[dict-item]
    command = asyncio.create_task(asyncio.sleep(60))
    runtime._gateway_work = {turn.id: {command}}

    async def persisted(*_args):
        return None

    runtime._persist_activity = persisted  # type: ignore[method-assign]
    get = store.get

    async def get_or_session(model, entity_id):
        if model is HarnessSession:
            return SimpleNamespace(id=entity_id)
        return await get(model, entity_id)

    store.get = get_or_session  # type: ignore[method-assign]
    goals = ChatGoalService(store, runtime)
    await _running(goals)

    await goals.add_note("session", GoalNoteCreate(text="Mine."))
    await asyncio.sleep(0)
    assert heard[-1][0] == "steer"
    assert STEP_INTERRUPTED not in heard[-1][1]
    assert active.interruptions == 0 and not command.cancelled()

    result = await goals.add_note(
        "session", GoalNoteCreate(text="Use host two.", author="butler")
    )
    await asyncio.sleep(0)
    assert result.delivery == "running_turn"
    assert heard[-1][0] == "now"
    assert "Use host two." in heard[-1][1]
    assert heard[-1][1].endswith(STEP_INTERRUPTED)
    # The command it cut off no longer holds the session's one-at-a-time gateway.
    assert active.interruptions == 1 and command.cancelled()


def test_note_routes_travel_on_control_capacity():
    assert command_lane("/api/v1/chat/sessions/s/goal/notes") == "control"
    assert (
        command_lane("/api/v1/chat/sessions/s/goal/notes/n", method="DELETE")
        == "control"
    )
    assert (
        command_lane("/api/v1/chat/sessions/s/goal/blocked-reason", method="PUT")
        == "control"
    )
    assert command_lane("/api/v1/chat/sessions/s/goal") == "work"


async def test_an_edited_note_keeps_its_place_and_is_heard_again(tmp_path):
    store = await _setup(tmp_path)
    goals = ChatGoalService(store)
    await _running(goals)
    first = await goals.add_note(
        "session", GoalNoteCreate(text="Use host one.", author="butler")
    )
    await goals.add_note("session", GoalNoteCreate(text="Save the logs."))
    goal = await goals.get("session")
    await store.update(
        ChatGoal, goal.id, mark_notes_delivered(goal, {first.note_id}, "turn-1")
    )

    same = await goals.edit_note(
        "session", first.note_id, GoalNoteEdit(text="Use host one.")
    )
    assert same.goal.supervisor_notes[0].delivered_turn_id == "turn-1"

    edited = (
        await goals.edit_note(
            "session", first.note_id, GoalNoteEdit(text=" Use host two. ")
        )
    ).goal
    assert [note.text for note in edited.supervisor_notes] == [
        "Use host two.",
        "Save the logs.",
    ]
    note = edited.supervisor_notes[0]
    assert (note.author, note.edited_by, note.delivered_turn_id) == (
        "butler",
        "operator",
        None,
    )
    turn = ChatTurn(
        engagement_id="project",
        session_id="session",
        goal_id=edited.id,
        provider_profile_id="provider",
        model="model",
    )
    heard = await guidance_addendum(
        edited, turn, {"guidance_revision": edited.guidance_revision - 1}
    )
    assert heard is not None
    assert "note edited" in heard.text and "Use host two." in heard.text

    with pytest.raises(NotFoundError):
        await goals.edit_note("session", "gone", GoalNoteEdit(text="Anything"))
    with pytest.raises(ValidationError):
        GoalNoteEdit(text="  ")


async def test_a_reworded_block_keeps_cores_reason_and_reaches_the_agent_once(
    tmp_path,
):
    store = await _setup(tmp_path)
    goals = ChatGoalService(store)
    running = await _running(goals)
    recorded = "Waiting on operator action operator-action:7c21: host is down."
    with pytest.raises(ConflictError):
        await goals.edit_block_reason(
            "session", GoalBlockReasonEdit(original=recorded, reason="Mine")
        )
    blocked = await goals.write(
        "session",
        GoalWrite(expected_revision=running.revision, action="block", reason=recorded),
    )

    app = FastAPI()
    app.include_router(goals_router(store), prefix="/api/v1")
    app.include_router(butler_board_router(store), prefix="/api/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://core"
    ) as client:
        saved = await client.put(
            "/api/v1/chat/sessions/session/goal/blocked-reason",
            json={"original": recorded, "reason": "Restarting the host tonight."},
        )
        board = await client.get("/api/v1/butler/board")
    assert saved.status_code == 200, saved.text
    assert "Blocked: Restarting the host tonight." in board.text
    goal = await goals.get("session")
    assert goal.status == ChatGoalStatus.BLOCKED
    assert goal.blocked_reason == blocked.blocked_reason == recorded
    assert goal.operator_block_reason["text"] == "Restarting the host tonight."
    assert "Restarting the host tonight." in _goal_status_line(BoardGoal.of(goal))
    with pytest.raises(ConflictError):
        await goals.edit_block_reason(
            "session", GoalBlockReasonEdit(original="An older block", reason="x")
        )

    resumed = await goals.write(
        "session", GoalWrite(expected_revision=goal.revision, action="resume")
    )
    assert resumed.operator_block_reason is None
    assert OPERATOR_BLOCK_REASON_KEY not in resumed.metadata
    [note] = resumed.supervisor_notes
    assert "Restarting the host tonight." in note.text and not note.standing
    assert "Restarting the host tonight." in _goal_progress_block(resumed)

    # The next block starts from Core's own words, and clearing restores them.
    again = await goals.write(
        "session",
        GoalWrite(expected_revision=resumed.revision, action="block", reason=recorded),
    )
    assert again.operator_block_reason is None
    await goals.edit_block_reason(
        "session", GoalBlockReasonEdit(original=recorded, reason="Mine")
    )
    cleared = await goals.edit_block_reason(
        "session", GoalBlockReasonEdit(original=recorded, reason=None)
    )
    assert cleared.operator_block_reason is None
