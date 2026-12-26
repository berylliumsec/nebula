"""Core stopping between saving a provider turn and starting it.

The turn stayed queued with no admission: no restart started it, and it
blocked every later message of its conversation.
"""

import asyncio
from types import SimpleNamespace

import pytest

from nebula.v3.butler_recovery import ButlerRecoveryAgent
from nebula.v3.chat import ChatService
from nebula.v3.domain import (
    AgentRun,
    ButlerRecoveryCase,
    ChatSubagent,
    ChatSubagentMessage,
    ChatSubagentMessageStatus,
    ChatSubagentStatus,
    ChatTurn,
    ChatTurnStatus,
    RunBackend,
    RunBudget,
    RunStatus,
)
from nebula.v3.mission_delegation import DelegatedMissionService
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_chat_subagents import (
    RoutedProvider,
    _call,
    _finish,
    _request,
    _response,
    _setup,
    _until,
)

pytestmark = pytest.mark.anyio


def _block(target, name, *, when=lambda _argument: True, after=False):
    """Never return from the first matching call: Core stops there."""

    reached = asyncio.Event()
    original = getattr(target, name)

    async def blocked(argument, **kwargs):
        if not when(argument):
            return await original(argument, **kwargs)
        if after:
            await original(argument, **kwargs)
        reached.set()
        await asyncio.Event().wait()

    setattr(target, name, blocked)
    return reached


async def _stop_inside(work, reached, *services) -> None:
    task = asyncio.create_task(work)
    await asyncio.wait(
        {task, asyncio.create_task(reached.wait())},
        timeout=10,
        return_when=asyncio.FIRST_COMPLETED,
    )
    assert reached.is_set(), task
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    for service in services:
        await service.shutdown()


async def _restart(store, provider) -> ChatService:
    chat = ChatService(store, provider_factory=lambda _: provider, worker_id="again")
    await chat.startup()
    await chat.resume_turns_stopped_by_core()
    await chat.subagents.reconcile_after_restart()
    return chat


async def _complete(store, turn_id) -> None:
    async def done():
        return (await store.get(ChatTurn, turn_id)).status == ChatTurnStatus.COMPLETE

    await _until(done, timeout=30)


@pytest.mark.parametrize("existing", [False, True])
async def test_restart_answers_a_saved_message(tmp_path, existing):
    provider = RoutedProvider([_response(text="One"), _response(text="Two")], [])
    store, project, _, chat = await _setup(tmp_path, provider)
    session_id = None
    if existing:
        first = await chat.prepare_async(_request(project, content="First"))
        await _complete(store, await chat.start_provider_turn(first))
        session_id = first.turn.session_id
    saved = await chat.prepare_async(
        _request(project, content="Hello", session_id=session_id)
    )
    await chat.shutdown()

    chat = await _restart(store, provider)
    await _complete(store, saved.turn.id)
    await chat.shutdown()


async def test_restart_runs_a_linked_subagent_and_closes_an_unlinked_turn(tmp_path):
    start = _call(
        "start", "start_subagent", task="Inspect.", name="Routes", context=None
    )
    for linked in (True, False):
        folder = tmp_path / str(linked)
        folder.mkdir()
        provider = RoutedProvider([start], [_response(text="Inspected.")])
        store, project, _, chat = await _setup(folder, provider)
        if linked:
            reached = _block(
                chat,
                "start_provider_turn",
                when=lambda item: item.turn.request_snapshot.get("subagent_child"),
            )
        else:
            reached = _block(
                chat,
                "prepare_owned" if hasattr(chat, "prepare_owned") else "prepare_async",
                when=lambda item: "Inspect." in item.messages[-1].content,
                after=True,
            )
        parent = await chat.prepare_async(
            _request(project, content="Go", allow_subagents=True)
        )
        await chat.start_provider_turn(parent)
        await asyncio.wait_for(reached.wait(), 10)
        await chat.shutdown()
        (child,) = [
            turn
            for turn in await store.list_entities(ChatTurn)
            if turn.id != parent.turn.id
        ]
        assert child.status == ChatTurnStatus.QUEUED

        chat = await _restart(store, provider)
        (record,) = await store.list_entities(ChatSubagent)
        if linked:
            await _complete(store, child.id)

            async def reported():
                latest = await store.get(ChatSubagent, record.id)
                return latest.status == ChatSubagentStatus.COMPLETED

            await _until(reported, timeout=30)
        else:
            assert record.status == ChatSubagentStatus.INTERRUPTED
            assert (
                await store.get(ChatTurn, child.id)
            ).status == ChatTurnStatus.CANCELLED
        await chat.shutdown()


@pytest.mark.parametrize("linked", [True, False])
async def test_restart_continues_or_repeats_a_subagent_round(tmp_path, linked):
    provider = RoutedProvider(
        [
            _call(
                "start", "start_subagent", task="Inspect.", name="Routes", context=None
            ),
            _call("wait", "wait_subagents", subagent_ids=[], mode=None),
            _finish("finish"),
            _response(text="Done."),
        ],
        [_response(text="First."), _response(text="Second.")],
    )
    store, project, _, chat = await _setup(tmp_path, provider)
    parent = await chat.prepare_async(
        _request(project, content="Go", allow_subagents=True)
    )
    await _complete(store, await chat.start_provider_turn(parent))

    async def ended():
        return (await store.list_entities(ChatSubagent))[
            0
        ].status == ChatSubagentStatus.COMPLETED

    await _until(ended, timeout=30)
    (record,) = await store.list_entities(ChatSubagent)
    message = await store.create(
        ChatSubagentMessage(
            engagement_id=project.id,
            parent_session_id=record.parent_session_id,
            subagent_id=record.id,
            direction="to_child",
            content="Check port 8443.",
        )
    )
    if linked:
        reached = _block(chat, "start_provider_turn")
    else:
        reached = _block(
            chat,
            "prepare_owned" if hasattr(chat, "prepare_owned") else "prepare_async",
            after=True,
        )
    await _stop_inside(
        chat.subagents._start_round(record, parent_turn_id=None), reached, chat
    )
    (child,) = [
        turn
        for turn in await store.list_entities(ChatTurn)
        if turn.status == ChatTurnStatus.QUEUED
    ]

    chat = await _restart(store, provider)
    if linked:
        await _complete(store, child.id)
    else:
        assert (await store.get(ChatTurn, child.id)).status == ChatTurnStatus.CANCELLED
        waiting = await store.get(ChatSubagentMessage, message.id)
        assert waiting.status == ChatSubagentMessageStatus.PENDING
        # The conversation is free again, so the round can be repeated.
        again = await chat.subagents._start_round(
            await store.get(ChatSubagent, record.id), parent_turn_id=None
        )
        await _complete(store, again.child_turn_id)
    await chat.shutdown()


@pytest.mark.parametrize("synthesis", [False, True])
async def test_restart_finishes_a_delegated_mission(tmp_path, synthesis):
    provider = RoutedProvider([_response(text="Answer"), _response(text="Final")], [])
    store, project, profile, chat = await _setup(tmp_path, provider)
    missions = DelegatedMissionService(store, chat, None)  # type: ignore[arg-type]
    if synthesis:
        # Only the watcher's own call may reach the end of the Mission here.
        missions._watch = lambda *_args, **_kwargs: None
    else:
        reached = _block(chat, "start_provider_turn")
    starting = missions.start(
        engagement_id=project.id,
        name="Review",
        objective="Review the routes",
        backend=RunBackend.NATIVE,
        provider_id=profile.id,
        harness_profile_id=None,
        harness_session_id=None,
        model="model-a",
        subagent_provider_id=None,
        subagent_model=None,
        mcp_server_ids=[],
        stages=[],
        budget=RunBudget(max_concurrency=2),
        tools_enabled=False,
        allow_cloud_tool_results=False,
    )
    if synthesis:
        run = await starting
        await _complete(store, run.metadata["supervisor_chat_turn_id"])
        reached = _block(chat, "start_provider_turn")
        starting = missions._synthesize(run, calls=0, artifact_queries=0)
    await _stop_inside(starting, reached, missions, chat)

    chat = await _restart(store, provider)
    missions = DelegatedMissionService(store, chat, None)  # type: ignore[arg-type]
    await missions.startup()

    async def ended():
        (saved,) = await store.list_entities(AgentRun)
        return saved.status == RunStatus.COMPLETE

    await _until(ended, timeout=30)
    (run,) = await store.list_entities(AgentRun)
    assert run.metadata["final_summary"] == ("Final" if synthesis else "Answer")
    await missions.shutdown()
    await chat.shutdown()


async def test_restart_runs_a_linked_butler_investigation(tmp_path):
    provider = RoutedProvider([_response(text="Looked.")], [])
    store, project, _, chat = await _setup(tmp_path, provider)
    case = await store.create(
        ButlerRecoveryCase(
            engagement_id=project.id,
            trigger="immediate",
            signal="goal.blocked",
            source_event_id="event",
            source_event_sequence=1,
            status="investigating",
            authority_revision=1,
            summary="A goal is blocked.",
        )
    )
    prepared = await chat.prepare_owned(_request(project, content="Look"))
    await ButlerRecoveryAgent._record_investigation_turn(
        SimpleNamespace(store=store),
        case.id,
        prepared.turn,
        admit=chat.provider_scheduler.enqueue,
    )
    await chat.shutdown()

    chat = await _restart(store, provider)
    await _complete(store, prepared.turn.id)
    assert (await store.get(ButlerRecoveryCase, case.id)).investigation_turn_ids == [
        prepared.turn.id
    ]
    await chat.shutdown()
