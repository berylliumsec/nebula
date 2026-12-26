from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import json

import pytest

from tests.v3.test_chat import FakeProvider, _profile
from nebula.v3.butler_monitors import (
    MONITOR_CONTEXT_KIND,
    ButlerMonitorService,
    MonitorError,
)
from nebula.v3.chat import ChatService
from nebula.v3.chat_goals import ChatGoalService, GoalCreate
from nebula.v3.chat_queue import ChatQueueService
from nebula.v3.domain import (
    GOAL_COMPLETION_PROPOSAL_KEY,
    utc_now,
    ButlerMonitor,
    ChatGoal,
    ChatGoalStatus,
    ChatQueue,
    ChatSession,
    Engagement,
)
from nebula.v3.deployment_protocol import BUTLER_HOME_PROJECT
from nebula.v3.storage import NebulaStore


async def setup_monitors(tmp_path):
    store = NebulaStore(tmp_path / "monitors.db")
    await store.create(Engagement(id="p", name="Sales"))
    profile = await store.create(_profile(local=True))
    await store.create(
        ChatSession(
            id="butler",
            engagement_id="p",
            provider_profile_id=profile.id,
            model="model-a",
            title="Butler",
            metadata={"control_assistant": True},
        )
    )
    await store.create(
        ChatSession(
            id="goal-chat",
            engagement_id="p",
            provider_profile_id=profile.id,
            model="model-a",
            title="Summarize the weekly sales export",
        )
    )
    goal = await store.create(
        ChatGoal(
            id="goal",
            engagement_id="p",
            session_id="goal-chat",
            objective="Summarize the weekly sales export and write a report.",
            completion_criteria=["A sales report exists"],
            plan=["Read the export", "Total by region", "Write", "Review"],
            status=ChatGoalStatus.RUNNING,
        )
    )
    chat = ChatService(
        store, provider_factory=lambda _: FakeProvider(profile.id, local=True)
    )
    queue = ChatQueueService(store, chat, None)
    return store, ButlerMonitorService(store, queue), queue, goal


async def bump(store, goal_id, **changes):
    goal = await store.get(ChatGoal, goal_id)
    async with store.transaction(immediate=True) as transaction:
        return await transaction.update(
            ChatGoal,
            goal.id,
            {"current_step": goal.current_step + 1, **changes},
            expected_revision=goal.revision,
        )


async def settle_queue(store):
    queue = await store.get(ChatQueue, "chat-queue-butler")
    items = [{**item, "status": "complete"} for item in queue.items]
    async with store.transaction(immediate=True) as transaction:
        await transaction.update(
            ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
        )


async def test_goal_activity_wakes_thread_once_until_resolved(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    monitor = await monitors.create(
        "butler",
        instruction="When it writes the sales report, open it for review.",
        goal=goal.id,
        request_key="first-monitor",
    )
    assert monitor.target_label == "Summarize the weekly sales export"
    # Nothing happened since it started: no wake.
    assert await monitors.tick() == 0
    # An ordinary goal turn (usage, step counter) is not an event.
    await bump(store, goal.id)
    assert await monitors.tick() == 0

    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 1
    items = (await queue.get("butler")).items
    assert len(items) == 1
    request = items[0]["request"]
    assert request["control_assistant"] is True
    attachment = request["context_attachments"][0]
    assert attachment["source_kind"] == MONITOR_CONTEXT_KIND
    packet = json.loads(attachment["text"])
    assert packet["monitors"][0]["monitor_id"] == monitor.id
    assert packet["monitors"][0]["new_activity"][0]["goal_id"] == goal.id
    assert packet["monitors"][0]["new_activity"][0]["events"] == [
        "moved to another plan step"
    ]

    # More activity while the wake waits joins the next one, not a second wake.
    await bump(store, goal.id, active_plan_index=2)
    assert await monitors.tick() == 0
    assert len((await queue.get("butler")).items) == 1

    resolved = await monitors.resolve(
        "butler", monitor.id, verdict="continue", note="No report yet."
    )
    assert resolved.status == "active" and resolved.pending_wake_key is None
    await settle_queue(store)
    # The bump during the wait is newer than what that wake offered.
    assert await monitors.tick() == 1

    await monitors.resolve("butler", monitor.id, verdict="done", note="Report opened.")
    assert (await store.get(ButlerMonitor, monitor.id)).status == "done"
    await settle_queue(store)
    await bump(store, goal.id, active_plan_index=3)
    assert await monitors.tick() == 0


async def test_a_wake_keeps_the_threads_knowledge_choice(tmp_path):
    """A wake must not switch knowledge off in a thread that has it on.

    In a harness thread the knowledge tools are part of the native tool list,
    so a wake that differed from the operator's turns replaced the thread's
    vendor session at every switch between the two.
    """

    from nebula.v3.domain import ChatTurn, ChatTurnStatus

    store, monitors, queue, goal = await setup_monitors(tmp_path)
    thread = await store.get(ChatSession, "butler")
    await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="butler",
            provider_profile_id=thread.provider_profile_id,
            model="model-a",
            status=ChatTurnStatus.COMPLETE,
            request_snapshot={
                "knowledge_enabled": True,
                "cloud_knowledge_confirmed": True,
            },
        )
    )
    await monitors.create(
        "butler", instruction="Keep me posted.", goal=goal.id, request_key="knowledge"
    )
    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 1
    request = (await queue.get("butler")).items[0]["request"]
    assert request["include_knowledge"] is True
    assert request["allow_cloud_knowledge"] is True


def test_promised_steps_are_promises_to_act_not_to_report():
    from nebula.v3.butler_monitors import promised_steps

    reply = (
        "The report is attached. **Next:** I'll run the independent review again. "
        "The monitor is still on. I'll tell you when the rerun lands.\n"
        "- When the export is committed, I'll request the review."
    )
    assert promised_steps(reply) == [
        "Next: I'll run the independent review again.",
        "When the export is committed, I'll request the review.",
    ]
    assert promised_steps("Nothing new; the monitor is still on.") == []


async def test_a_reply_that_promises_a_step_gets_one_core_check(tmp_path):
    """Core runs nothing a Butler reply only promises, so it asks Butler once."""

    from nebula.v3.butler_monitors import PROMISE_KEY_PREFIX
    from nebula.v3.domain import ChatMessage, ChatRole

    store, monitors, queue, _goal = await setup_monitors(tmp_path)

    async def say(sequence, role, content, **metadata):
        return await store.create(
            ChatMessage(
                engagement_id="p",
                session_id="butler",
                sequence=sequence,
                role=role,
                content=content,
                metadata=metadata,
            )
        )

    await say(1, ChatRole.USER, "Attach the sales summary.")
    quiet = await say(
        2, ChatRole.ASSISTANT, "Attached. I'll tell you when it is reviewed."
    )
    assert await monitors.follow_through("butler", quiet.id) is False

    await say(3, ChatRole.USER, "And the review?")
    reply = await say(4, ChatRole.ASSISTANT, "Next: I'll run the independent review.")
    assert await monitors.follow_through("butler", reply.id) is True
    # Saved once: a second call for the same reply queues nothing more.
    assert await monitors.follow_through("butler", reply.id) is False
    item = (await queue.get("butler")).items[0]
    assert item["key"] == PROMISE_KEY_PREFIX + reply.id
    attachment = item["request"]["context_attachments"][0]
    assert attachment["source_kind"] == MONITOR_CONTEXT_KIND
    assert json.loads(attachment["text"])["promises"] == [
        "Next: I'll run the independent review."
    ]

    # The reply to that check is never checked again.
    await say(
        5,
        ChatRole.USER,
        item["request"]["messages"][0]["content"],
        context_attachments=[attachment],
    )
    answer = await say(6, ChatRole.ASSISTANT, "Ran it; I'll mark it ready next.")
    assert await monitors.follow_through("butler", answer.id) is False

    # Nor is a reply the operator has already answered.
    older = await say(7, ChatRole.ASSISTANT, "I'll merge the branch.")
    await say(8, ChatRole.USER, "Wait, don't.")
    assert await monitors.follow_through("butler", older.id) is False


async def test_ended_goal_closes_monitor_without_verdict(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    monitor = await monitors.create(
        "butler",
        instruction="Keep me posted.",
        goal=goal.id,
        until="target_ends",
        request_key="posted-monitor",
    )
    await bump(store, goal.id, status=ChatGoalStatus.CANCELLED)
    assert await monitors.tick() == 1
    packet = json.loads(
        (await queue.get("butler")).items[0]["request"]["context_attachments"][0][
            "text"
        ]
    )
    assert packet["monitors"][0]["target_ended"] is True
    # The wake's turn ends and Butler never resolved it.
    await settle_queue(store)
    assert await monitors.tick() == 0
    closed = await store.get(ButlerMonitor, monitor.id)
    assert closed.status == "target_ended"
    assert closed.history[-1]["verdict"] == "no_verdict"


async def test_targets_and_refusals(tmp_path):
    store, monitors, _, goal = await setup_monitors(tmp_path)
    await store.create(Engagement(id="other", name="Other"))
    targets = await monitors.targets("butler")
    assert targets["projects"][0]["goals"][0]["goal_id"] == goal.id
    with pytest.raises(MonitorError):
        await monitors.create(
            "butler", instruction="x", project="other", request_key="other-project"
        )
    with pytest.raises(MonitorError):
        await monitors.create(
            "goal-chat", instruction="x", goal=goal.id, request_key="not-butler"
        )
    # A retried request key returns the same monitor.
    first = await monitors.create(
        "butler", instruction="Watch it.", request_key="retry-key-1"
    )
    again = await monitors.create(
        "butler", instruction="Watch it.", request_key="retry-key-1"
    )
    assert first.id == again.id and first.target_kind == "project"
    await store.delete_chat_session("butler")
    assert await store.count(ButlerMonitor) == 0


async def test_butler_finds_and_starts_a_monitor_by_asking(tmp_path):
    from nebula.v3.artifacts import ArtifactStore
    from nebula.v3.butler_capabilities import ButlerCapabilities
    from nebula.v3.domain import ChatTurn

    store, _, _, goal = await setup_monitors(tmp_path)
    turn = await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="butler",
            model="model-a",
            provider_profile_id=(
                await store.get(ChatSession, "butler")
            ).provider_profile_id,
        )
    )
    capabilities = await ButlerCapabilities.create(
        store, ArtifactStore(tmp_path / "artifacts"), "p", operator_turn_id=turn.id
    )
    found = await capabilities.search({"query": "monitor a goal until a report"})
    assert "nebula.monitors.create" in [item["operation"] for item in found["matches"]]
    result = await capabilities.invoke(
        {
            "operation": "nebula.monitors.create",
            "arguments": {
                "instruction": "Tell me when the sales report exists.",
                "goal_id": goal.id,
                "request_id": "butler-asked-1",
            },
        },
        change=True,
    )
    assert result["monitor"]["created_by"] == "butler"
    listed = await capabilities.invoke(
        {"operation": "nebula.monitors.list", "arguments": {}}, change=False
    )
    assert [item["target_label"] for item in listed["monitors"]] == [
        "Summarize the weekly sales export"
    ]


async def test_goal_card_lists_the_monitors_watching_its_goal(tmp_path):
    store, monitors, _, goal = await setup_monitors(tmp_path)
    assert await monitors.goal_watchers("goal-chat") == []
    on_goal = await monitors.create(
        "butler",
        instruction="Tell me when the report exists.",
        goal=goal.id,
        request_key="card-goal",
    )
    on_project = await monitors.create(
        "butler", instruction="Keep me posted.", request_key="card-project"
    )
    watching = await monitors.goal_watchers("goal-chat")
    assert [item["id"] for item in watching] == [on_goal.id, on_project.id]
    assert watching[0]["thread_title"] and watching[0]["created_at"]
    await monitors.cancel("butler", on_goal.id)
    assert [item["id"] for item in await monitors.goal_watchers("goal-chat")] == [
        on_project.id
    ]
    assert await monitors.goal_watchers("no-such-chat") == []


async def test_monitor_wakes_only_on_its_chosen_events(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    with pytest.raises(MonitorError):
        await monitors.create(
            "butler",
            instruction="x",
            goal=goal.id,
            wake_on=["weather"],
            request_key="bad-events",
        )
    monitor = await monitors.create(
        "butler",
        instruction="Tell me when it is blocked.",
        goal=goal.id,
        wake_on=["blocked", "status"],
        request_key="blocked-only",
    )
    assert monitor.wake_on == ["status", "blocked"]
    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 0
    # The step change was recorded, so it is not offered later either.
    assert (await store.get(ButlerMonitor, monitor.id)).goal_marks[goal.id]["step"] == 1
    await bump(store, goal.id, blocked_reason="Waiting for the export file.")
    assert await monitors.tick() == 1
    packet = json.loads(
        (await queue.get("butler")).items[0]["request"]["context_attachments"][0][
            "text"
        ]
    )
    assert packet["monitors"][0]["new_activity"][0]["events"] == [
        "blocked or block reason changed"
    ]
    current = await store.get(ButlerMonitor, monitor.id)
    edited = await monitors.update(
        "butler", monitor.id, expected_revision=current.revision, wake_on=["evidence"]
    )
    assert edited.wake_on == ["evidence"]


async def test_replies_wake_at_most_once_per_interval(tmp_path):
    from datetime import timedelta

    from nebula.v3.butler_monitors import goal_events

    now = utc_now()
    old = {"status": "running", "replies": "m1", "replies_at": now.isoformat()}
    new = {"status": "running", "replies": "m2"}
    events, recorded = goal_events(
        old, new, ["status", "replies"], reply_interval_minutes=10, now=now
    )
    # Held back: the mark keeps the old reply so it is offered once due.
    assert events == [] and recorded["replies"] == "m1"
    events, recorded = goal_events(
        old,
        new,
        ["status", "replies"],
        reply_interval_minutes=10,
        now=now + timedelta(minutes=11),
    )
    assert events == ["replies"] and recorded["replies"] == "m2"
    # Without replies chosen, a reply is not an event.
    assert (
        goal_events(old, new, ["status"], reply_interval_minutes=10, now=now)[0] == []
    )


async def test_a_failed_check_never_pauses_the_queue_and_is_offered_again(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    monitor = await monitors.create(
        "butler",
        instruction="Watch it.",
        goal=goal.id,
        request_key="retry-check",
    )
    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 1
    current = await queue.get("butler")
    await queue.review(
        current, current.items[0]["id"], "Follow-up could not be dispatched"
    )
    after = await queue.get("butler")
    assert after.paused is False
    assert after.items[0]["status"] == "cancelled" and after.items[0]["dispatch_failed"]
    # The pass settles the failed check and offers the same activity again.
    assert await monitors.tick() == 0
    retried = await store.get(ButlerMonitor, monitor.id)
    assert retried.failed_wakes == 1 and "retrying" in retried.last_error
    assert await monitors.tick() == 1
    assert len((await queue.get("butler")).items) == 2


async def test_two_passes_over_the_same_state_queue_one_check(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    await monitors.create(
        "butler",
        instruction="Watch it.",
        goal=goal.id,
        request_key="dedupe-check",
    )
    await bump(store, goal.id, active_plan_index=1)
    other = ButlerMonitorService(store, queue)
    stale = await monitors.thread_monitors("butler")
    assert await monitors.tick() == 1
    # A second worker that read the monitors before the first wake was saved.
    await other._tick_thread("butler", stale)
    assert len((await queue.get("butler")).items) == 1


async def test_stopping_a_monitor_withdraws_its_queued_check(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    monitor = await monitors.create(
        "butler",
        instruction="Send the report for review.",
        goal=goal.id,
        request_key="stop-check",
    )
    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 1
    assert (await queue.get("butler")).items[0]["status"] == "queued"
    # Butler (no queue service) stops it while the check waits behind a turn.
    await ButlerMonitorService(store).cancel("butler", monitor.id)
    item = (await queue.get("butler")).items[0]
    assert item["status"] == "cancelled"
    assert not item.get("dispatch_failed")
    await bump(store, goal.id, active_plan_index=2)
    assert await monitors.tick() == 0


async def test_a_check_queued_by_a_pass_that_raced_a_stop_is_withdrawn(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    monitor = await monitors.create(
        "butler",
        instruction="Watch it.",
        goal=goal.id,
        request_key="race-check",
    )
    await bump(store, goal.id, active_plan_index=1)
    stale = await monitors.thread_monitors("butler")
    # The operator stops it after the pass read it as active.
    await monitors.cancel("butler", monitor.id)
    assert await monitors._tick_thread("butler", stale) is False
    assert [item["status"] for item in (await queue.get("butler")).items] == [
        "cancelled"
    ]
    assert (await store.get(ButlerMonitor, monitor.id)).pending_wake_key is None


async def test_stopping_one_monitor_keeps_a_check_another_still_waits_on(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    first = await monitors.create(
        "butler",
        instruction="Watch it.",
        goal=goal.id,
        request_key="shared-one",
    )
    await monitors.create(
        "butler",
        instruction="Also watch it.",
        goal=goal.id,
        request_key="shared-two",
    )
    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 1
    await monitors.cancel("butler", first.id)
    assert (await queue.get("butler")).items[0]["status"] == "queued"


async def test_harness_butler_thread_wake_dispatches_with_its_saved_child_runtime(
    tmp_path,
):
    """A harness Butler thread's wake runs with the child runtime it saved."""

    from tests.v3.test_harness_provider_subagents import _setup
    from nebula.v3.domain import HarnessTurn

    store, project, harness, chat, _adapter, runtime = await _setup(tmp_path)
    setting = {"harness_profile_id": harness.id, "model": "gpt-test"}
    thread, _, first = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt="Keep an eye on the export goal.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        provider_subagent=setting,
        allow_agent_messaging=True,
        control_assistant=True,
    )
    await (await runtime.start_chat_turn(first.id))
    thread = await store.get(ChatSession, thread.id)
    await store.update(
        ChatSession,
        thread.id,
        {"metadata": {**thread.metadata, "allow_subagents": True}},
        expected_revision=thread.revision,
    )
    await store.create(
        ChatSession(
            id="goal-chat",
            engagement_id=project.id,
            provider_profile_id="provider",
            model="model-a",
            title="Summarize the export",
        )
    )
    goal = await store.create(
        ChatGoal(
            id="goal",
            engagement_id=project.id,
            session_id="goal-chat",
            objective="Summarize the export.",
            completion_criteria=["A summary exists"],
            plan=["Read", "Write"],
            status=ChatGoalStatus.RUNNING,
        )
    )
    queue = ChatQueueService(store, chat, runtime)
    monitors = ButlerMonitorService(store, queue)
    await monitors.create(
        thread.id, instruction="Watch it.", goal=goal.id, request_key="harness"
    )
    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 1

    for _ in range(200):
        current = await queue.get(thread.id)
        await queue.step(current)
        item = (await queue.get(thread.id)).items[0]
        if item["status"] in {"complete", "cancelled", "needs_review"}:
            break
        await asyncio.sleep(0.01)
    assert item["status"] == "complete", item.get("detail")
    turn = await store.get(HarnessTurn, item["harness_turn_id"])
    assert turn.metadata["provider_subagent"]["harness_profile_id"] == harness.id
    await runtime.shutdown()


async def test_butler_threads_are_told_to_hold_promised_steps_in_monitors(tmp_path):
    """A reply that only promises a step is never run, so Butler is told so."""

    from tests.v3.test_harness_provider_subagents import _setup
    from nebula.v3.butler_instructions import FOLLOW_THROUGH_GUIDANCE

    store, project, harness, _chat, _adapter, runtime = await _setup(tmp_path)
    _thread, _, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt="Attach the sales summary to the report.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        control_assistant=True,
    )
    assert FOLLOW_THROUGH_GUIDANCE in turn.metadata["standing_instructions"]["text"]
    await runtime.shutdown()


async def test_a_saved_harness_butler_reply_reaches_the_promise_check(tmp_path):
    from tests.v3.test_harness_provider_subagents import _setup
    from nebula.v3.domain import ChatMessage, ChatRole

    store, project, harness, _chat, _adapter, runtime = await _setup(tmp_path)
    heard: list[tuple[str, str]] = []

    async def listener(session_id: str, message_id: str) -> None:
        heard.append((session_id, message_id))

    runtime.butler_turn_listener = listener
    thread, _, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt="Attach the sales summary to the report.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        control_assistant=True,
    )
    await (await runtime.start_chat_turn(turn.id))
    for _ in range(100):
        if heard:
            break
        await asyncio.sleep(0.02)
    reply = next(
        item
        for item in await store.list_session_entities(ChatMessage, thread.id)
        if item.role == ChatRole.ASSISTANT
    )
    assert heard == [(thread.id, reply.id)]
    await runtime.shutdown()


async def test_a_wake_moves_the_thread_to_butlers_current_account(tmp_path):
    """After the operator switches Butler's account, a wake runs on the new one."""

    from tests.v3.test_harness_provider_subagents import _setup
    from nebula.v3.domain import HarnessProfile, HarnessSession, HarnessTurn

    store, project, harness, chat, _adapter, runtime = await _setup(tmp_path)
    chat.runtime_switcher.harness_runtime = runtime
    second = await store.create(
        harness.model_copy(update={"id": "codex-2", "name": "Second account"})
    )
    second = await store.update(
        HarnessProfile,
        second.id,
        {"capabilities": {**second.capabilities.model_dump(), "models": ["gpt-test"]}},
        expected_revision=second.revision,
    )
    thread, _, first = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt="Keep an eye on the export goal.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        control_assistant=True,
    )
    await (await runtime.start_chat_turn(first.id))
    thread = await store.get(ChatSession, thread.id)
    thread = await store.update(
        ChatSession,
        thread.id,
        {"metadata": {**thread.metadata, "butler_thread": True}},
        expected_revision=thread.revision,
    )
    # Butler's own chat is already on the second account.
    butler, _, opening = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=second.id,
        model=None,
        prompt="Hello Butler.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        control_assistant=True,
    )
    await (await runtime.start_chat_turn(opening.id))
    await store.create(
        ChatSession(
            id="goal-chat",
            engagement_id=project.id,
            provider_profile_id="provider",
            model="model-a",
            title="Summarize the export",
        )
    )
    goal = await store.create(
        ChatGoal(
            id="goal",
            engagement_id=project.id,
            session_id="goal-chat",
            objective="Summarize the export.",
            completion_criteria=["A summary exists"],
            plan=["Read", "Write"],
            status=ChatGoalStatus.RUNNING,
        )
    )
    queue = ChatQueueService(store, chat, runtime)
    monitors = ButlerMonitorService(store, queue)
    await monitors.create(
        thread.id, instruction="Watch it.", goal=goal.id, request_key="account"
    )
    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 1

    assert (await store.get(ChatSession, thread.id)).harness_profile_id == second.id
    for _ in range(200):
        current = await queue.get(thread.id)
        await queue.step(current)
        item = (await queue.get(thread.id)).items[0]
        if item["status"] in {"complete", "cancelled", "needs_review"}:
            break
        await asyncio.sleep(0.01)
    assert item["status"] == "complete", item.get("detail")
    turn = await store.get(HarnessTurn, item["harness_turn_id"])
    assert (
        await store.get(HarnessSession, turn.harness_session_id)
    ).harness_profile_id == second.id
    await runtime.shutdown()


async def test_butler_monitors_for_two_goals_wake_only_their_own_threads(tmp_path):
    from nebula.v3.artifacts import ArtifactStore
    from nebula.v3.butler_capabilities import ButlerCapabilities
    from nebula.v3.domain import ChatTurn

    store, monitors, queue, goal = await setup_monitors(tmp_path)
    profile_id = (await store.get(ChatSession, "butler")).provider_profile_id
    for session_id, title in (
        ("butler-b", "Butler B"),
        ("other-chat", "Write the forecast"),
    ):
        await store.create(
            ChatSession(
                id=session_id,
                engagement_id="p",
                provider_profile_id=profile_id,
                model="model-a",
                title=title,
                metadata={"control_assistant": True}
                if session_id == "butler-b"
                else {},
            )
        )
    other = await store.create(
        ChatGoal(
            engagement_id="p",
            session_id="other-chat",
            objective="Write the forecast.",
            completion_criteria=["A forecast exists"],
            plan=["Draft", "Review"],
            status=ChatGoalStatus.RUNNING,
        )
    )

    async def ask(thread: str, arguments: dict) -> dict:
        turn = await store.create(
            ChatTurn(
                engagement_id="p",
                session_id=thread,
                model="model-a",
                provider_profile_id=profile_id,
            )
        )
        capabilities = await ButlerCapabilities.create(
            store, ArtifactStore(tmp_path / "artifacts"), "p", operator_turn_id=turn.id
        )
        return await capabilities.invoke(
            {"operation": "nebula.monitors.create", "arguments": arguments},
            change=True,
        )

    # No silent project-wide monitor: Butler must name the goal or the project.
    with pytest.raises(Exception, match="goal_id"):
        await ask(
            "butler",
            {"instruction": "Watch the sales goal.", "request_id": "no-target-1"},
        )
    # The "About the chat" preamble gives Butler the goal chat's conversation id.
    first = await ask(
        "butler",
        {
            "instruction": "Watch the sales goal.",
            "goal_id": "goal-chat",
            "request_id": "sales-goal-1",
        },
    )
    assert first["monitor"]["target_kind"] == "goal"
    assert first["monitor"]["target_goal_id"] == goal.id
    await ask(
        "butler-b",
        {
            "instruction": "Watch the forecast.",
            "goal_id": other.id,
            "request_id": "forecast-1",
        },
    )

    await bump(store, other.id, active_plan_index=1)
    assert await monitors.tick() == 1
    assert (await queue.get("butler")).items == []
    assert len((await queue.get("butler-b")).items) == 1


async def test_a_watched_goal_wakes_only_the_thread_monitoring_it(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    profile_id = (await store.get(ChatSession, "butler")).provider_profile_id
    await store.create(
        ChatSession(
            id="butler-b",
            engagement_id="p",
            provider_profile_id=profile_id,
            model="model-a",
            title="Butler B",
            metadata={"control_assistant": True},
        )
    )
    owned = await monitors.create(
        "butler", instruction="Tell me when the sales goal moves.", goal=goal.id
    )
    # Another thread watches every goal in the project.
    await monitors.create(
        "butler-b", instruction="Keep me posted on this project.", project="p"
    )

    await bump(store, goal.id, active_plan_index=1)
    assert await monitors.tick() == 1
    assert len((await queue.get("butler")).items) == 1
    assert (await queue.get("butler-b")).items == []
    # The goal card names only the thread that wakes for it.
    assert [row["session_id"] for row in await monitors.goal_watchers("goal-chat")] == [
        "butler"
    ]

    # Once that monitor ends, the project monitor does not replay what it skipped.
    await monitors.cancel("butler", owned.id)
    assert await monitors.tick() == 0
    assert (await queue.get("butler-b")).items == []

    # A goal no thread monitors on its own still wakes the project monitor.
    await store.create(
        ChatSession(
            id="other-chat",
            engagement_id="p",
            provider_profile_id=profile_id,
            model="model-a",
            title="Write the forecast",
        )
    )
    other = await store.create(
        ChatGoal(
            engagement_id="p",
            session_id="other-chat",
            objective="Write the forecast.",
            completion_criteria=["A forecast exists"],
            plan=["Draft", "Review"],
            status=ChatGoalStatus.RUNNING,
        )
    )
    await bump(store, other.id, active_plan_index=1)
    assert await monitors.tick() == 1
    items = (await queue.get("butler-b")).items
    assert len(items) == 1
    packet = json.loads(items[0]["request"]["context_attachments"][0]["text"])
    assert [row["goal_id"] for row in packet["monitors"][0]["new_activity"]] == [
        other.id
    ]


async def test_a_goals_message_starts_an_idle_butler_conversation(tmp_path):
    from nebula.v3.butler_monitors import MESSAGE_KEY_PREFIX
    from nebula.v3.chat_agent_messages import AgentMessageService
    from nebula.v3.domain import ToolCallOrigin
    from nebula.v3.tools import ToolInvocation

    store, monitors, queue, _goal = await setup_monitors(tmp_path)
    for session_id in ("butler", "goal-chat"):
        session = await store.get(ChatSession, session_id)
        await store.update(
            ChatSession,
            session.id,
            {"metadata": {**session.metadata, "allow_agent_messaging": True}},
            expected_revision=session.revision,
        )
    butler = await store.get(ChatSession, "butler")
    other = await store.create(
        butler.model_copy(
            update={
                "id": "other-chat",
                "title": "Another chat",
                "metadata": {"allow_agent_messaging": True},
            }
        )
    )
    service = AgentMessageService(store)
    service.butler_wake = monitors.wake_for_message

    def call(sender: str, key: str) -> ToolInvocation:
        return ToolInvocation(
            engagement_id="p",
            run_id="turn-1",
            origin=ToolCallOrigin.CHAT,
            chat_session_id=sender,
            chat_turn_id="turn-1",
            tool_name="send_agent_message",
            arguments={},
            workspace=tmp_path,
            idempotency_key=key,
        )

    sends = await asyncio.gather(
        service.send(call("goal-chat", "a"), "butler", "The report is ready."),
        service.send(call(other.id, "b"), "butler", '"' * 20_000),
    )
    assert [item["delivery"] for item in sends] == ["woken", "woken"]
    items = {item["key"]: item for item in (await queue.get("butler")).items}
    assert set(items) == {MESSAGE_KEY_PREFIX + item["message_id"] for item in sends}
    packets = [
        json.loads(
            items[MESSAGE_KEY_PREFIX + item["message_id"]]["request"][
                "context_attachments"
            ][0]["text"]
        )["agent_message"]
        for item in sends
    ]
    assert packets[0]["content"] == "The report is ready."
    assert packets[0]["sender_session_id"] == "goal-chat"
    assert "content_clipped" in packets[1]

    # Only Butler is started, and Butler's own messages start nobody.
    to_chat = await service.send(call("butler", "c"), other.id, "Please check it.")
    assert to_chat["delivery"] == "queued"
    assert not (await queue.get(other.id)).items


async def test_a_message_wake_shows_butler_the_message_past_its_backlog(tmp_path):
    """The harness turn's prompt carries the new message, not only old ones."""

    from tests.v3.test_harness_provider_subagents import _setup
    from nebula.v3.domain import ChatAgentMessage, HarnessTurn

    store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
    if runtime.agent_messages is None:
        runtime.bind_agent_messages(chat.agent_messages)
    thread, _, first = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt="Look after the export goal.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        allow_agent_messaging=True,
        control_assistant=True,
    )
    await (await runtime.start_chat_turn(first.id))
    goal_chat = await store.create(
        ChatSession(
            id="goal-chat",
            engagement_id=project.id,
            provider_profile_id="provider",
            model="model-a",
            title="Summarize the export",
        )
    )
    for index in range(4):
        await store.create(
            ChatAgentMessage(
                engagement_id=project.id,
                sender_session_id=goal_chat.id,
                recipient_session_id=thread.id,
                content=f"old {index} " + "x" * 15_000,
                transcript_message_id=f"old-{index}",
                idempotency_key=f"old-{index}",
            )
        )
    newest = await store.create(
        ChatAgentMessage(
            engagement_id=project.id,
            sender_session_id=goal_chat.id,
            recipient_session_id=thread.id,
            content="The export summary is ready for review.",
            transcript_message_id="newest",
            idempotency_key="newest",
        )
    )
    queue = ChatQueueService(store, chat, runtime)
    monitors = ButlerMonitorService(store, queue)
    assert await monitors.wake_for_message(goal_chat, newest) is True
    for _ in range(200):
        await queue.step(await queue.get(thread.id))
        item = (await queue.get(thread.id)).items[0]
        if item["status"] in {"complete", "cancelled", "needs_review"}:
            break
        await asyncio.sleep(0.01)
    assert item["status"] == "complete", item.get("detail")
    turn = await store.get(HarnessTurn, item["harness_turn_id"])
    assert newest.id not in turn.metadata["agent_messages_delivered"]
    prompts = " ".join(
        prompt for connection in adapter.connections for prompt in connection.prompts
    )
    assert "The export summary is ready for review." in prompts
    await runtime.shutdown()


@pytest.mark.parametrize("last_request", [True, False])
async def test_a_message_to_a_working_provider_butler_gets_exactly_one_turn(
    tmp_path, last_request
):
    """One sent during the last model request gets a turn; one the turn reads does not."""

    from nebula.v3.chat import ChatCompletionRequest
    from nebula.v3.domain import (
        ChatTurn,
        ProviderCapabilityVerification,
        ProviderProfile,
        ProviderVerificationStatus,
    )
    from nebula.v3.providers import ModelResponse, ToolCall
    from tests.v3.test_chat_agent_messages import _invocation, _session

    store = NebulaStore(tmp_path / "busy.db")
    project = await store.create(Engagement(name="Sales"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
            metadata={"default_model": "model-a"},
            capability_verifications={
                "model-a": ProviderCapabilityVerification(
                    model="model-a", status=ProviderVerificationStatus.VERIFIED
                )
            },
            privacy={"local_only": True},
        )
    )
    entered, release = asyncio.Event(), asyncio.Event()

    class GatedProvider(FakeProvider):
        async def complete(self, request):
            if not request.metadata.get("operation") and not entered.is_set():
                entered.set()
                await release.wait()
                if not last_request:
                    return ModelResponse(
                        provider_id=self.config.id,
                        model="model-a",
                        text="",
                        tool_calls=[
                            ToolCall(id="c1", name="list_agents", arguments={})
                        ],
                        finish_reason="tool_calls",
                    )
            return await super().complete(request)

    provider = GatedProvider(profile.id, local=True)
    chat = ChatService(store, provider_factory=lambda _: provider)
    queue = ChatQueueService(store, chat, None)
    chat.agent_messages.butler_wake = ButlerMonitorService(
        store, queue
    ).wake_for_message
    prepared = await chat.prepare_async(
        ChatCompletionRequest(
            engagement_id=project.id,
            provider_id=profile.id,
            model="model-a",
            messages=[{"role": "user", "content": "How is the export going?"}],
            include_knowledge=False,
            control_assistant=True,
        )
    )
    butler = prepared.session
    goal = await _session(store, project.id, "Goal")
    reply = asyncio.create_task(chat.complete(prepared))
    await asyncio.wait_for(entered.wait(), 10)
    sent = await chat.agent_messages.send(
        _invocation(goal, tmp_path), butler.id, "May I send the report?"
    )
    assert sent["delivery"] == "queued" and "Butler is working" in sent["note"]
    await queue.step(await queue.get(butler.id))
    release.set()
    await asyncio.wait_for(reply, 20)
    assert bool(await chat.agent_messages.pending(butler.id)) is last_request
    for _ in range(400):
        await queue.step(await queue.get(butler.id))
        (item,) = (await queue.get(butler.id)).items
        if item["status"] in {"complete", "cancelled", "needs_review"}:
            break
        await asyncio.sleep(0.01)
    turns = await store.list_session_entities(ChatTurn, butler.id)
    assert (item["status"], len(turns)) == (
        ("complete", 2) if last_request else ("cancelled", 1)
    ), item.get("detail")
    assert await chat.agent_messages.pending(butler.id) == []
    await chat.shutdown()


@pytest.mark.parametrize("blocked_by", ["paused", "held"])
async def test_a_sender_is_told_why_butler_does_not_start_yet(tmp_path, blocked_by):
    from nebula.v3.chat_agent_messages import AgentMessageService
    from nebula.v3.domain import ChatTurn, ProjectHold
    from tests.v3.test_chat_agent_messages import _invocation

    store, monitors, queue, _goal = await setup_monitors(tmp_path)
    for session_id in ("butler", "goal-chat"):
        session = await store.get(ChatSession, session_id)
        await store.update(
            ChatSession,
            session.id,
            {"metadata": {**session.metadata, "allow_agent_messaging": True}},
            expected_revision=session.revision,
        )
    if blocked_by == "paused":
        waiting = await queue.get("butler")
        await store.create(waiting.model_copy(update={"paused": True}))
    else:
        await store.create(
            ProjectHold(engagement_id="p", status="held", reason="Core update")
        )
    service = AgentMessageService(store)
    service.butler_wake = monitors.wake_for_message
    sent = await service.send(
        _invocation(await store.get(ChatSession, "goal-chat"), tmp_path),
        "butler",
        "May I send the report?",
    )
    assert sent["delivery"] == "queued"
    assert "no turn starts on it yet" in sent["note"]
    assert ("paused" if blocked_by == "paused" else "Core update") in sent["note"]
    await queue.step(await queue.get("butler"))
    assert [item["status"] for item in (await queue.get("butler")).items] == ["queued"]
    assert await store.list_session_entities(ChatTurn, "butler") == []


async def _events(queue):
    items = (await queue.get("butler")).items
    packet = json.loads(items[-1]["request"]["context_attachments"][0]["text"])
    return [goal["events"] for goal in packet["monitors"][0]["new_activity"]]


async def test_needs_you_wakes_once_per_wait_of_a_parked_harness_goal(tmp_path):
    from nebula.v3.credentials import CredentialStore
    from nebula.v3.domain import (
        ChatBackend,
        ChatTurn,
        HarnessInteraction,
        HarnessInteractionKind,
        HarnessInteractionStatus,
        HarnessProfile,
        HarnessSession,
        HarnessSessionStatus,
        HarnessTurn,
        HarnessTurnOrigin,
        HarnessTurnStatus,
    )
    from nebula.v3.harnesses import HarnessInteractionRequest, HarnessRuntimeService

    store, monitors, queue, goal = await setup_monitors(tmp_path)
    await store.create(
        HarnessProfile(
            id="claude",
            name="Claude",
            kind="claude_agent_sdk",
            executable="/bin/true",
            default_model="m",
        )
    )
    session = await store.create(
        HarnessSession(
            engagement_id="p",
            harness_profile_id="claude",
            status=HarnessSessionStatus.RUNNING,
            model="m",
        )
    )
    chat_turn = await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="goal-chat",
            backend=ChatBackend.HARNESS,
            model="m",
            goal_id=goal.id,
        )
    )
    turn = await store.create(
        HarnessTurn(
            engagement_id="p",
            harness_session_id=session.id,
            origin=HarnessTurnOrigin.CHAT,
            chat_turn_id=chat_turn.id,
            chat_session_id="goal-chat",
            status=HarnessTurnStatus.RUNNING,
            prompt="go",
        )
    )
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: None,
    )
    for target in ({"goal": goal.id}, {"project": "p"}):
        monitor = await monitors.create(
            "butler",
            instruction="Tell me when it needs me.",
            wake_on=["needs_you"],
            **target,
        )

        async def ask(number):
            identifier, _ = await runtime._request_interaction(
                turn.id,
                HarnessInteractionRequest(
                    kind=HarnessInteractionKind.USER_INPUT,
                    vendor_request_id=f"v{number}",
                    prompt="Proceed?",
                ),
            )
            return identifier

        async def answer(identifier):
            row = await store.get(HarnessInteraction, identifier)
            await store.update(
                HarnessInteraction,
                row.id,
                {
                    "status": HarnessInteractionStatus.ANSWERED,
                    "response": {},
                    "resolved_at": utc_now(),
                },
                expected_revision=row.revision,
            )
            await runtime._start_owner(turn)

        async def settled_ticks():
            await settle_queue(store)
            return [await monitors.tick() for _ in range(3)]

        first = await ask(1)
        assert await monitors.tick() == 1
        assert await _events(queue) == [["waiting for the operator's approval"]]
        assert await settled_ticks() == [0, 0, 0]
        # The next request inside the same turn is another wait, even when no
        # pass ran between the answer and the request.
        await answer(first)
        second = await ask(2)
        assert await monitors.tick() == 1
        assert await settled_ticks() == [0, 0, 0]
        # An answer is no event.
        await answer(second)
        assert await monitors.tick() == 0
        assert (await store.get(ChatGoal, goal.id)).revision == goal.revision
        await monitors.cancel("butler", monitor.id)


async def test_a_resumed_goal_is_not_offered_as_stalled(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    await monitors.create(
        "butler",
        instruction="Tell me when it stalls.",
        goal=goal.id,
        wake_on=["stalled"],
    )
    await bump(store, goal.id, consecutive_stalls=3)
    assert await monitors.tick() == 1
    assert await _events(queue) == [["no progress for 3 turns"]]
    await settle_queue(store)
    await monitors.tick()
    await bump(store, goal.id, consecutive_stalls=0)
    assert await monitors.tick() == 0


async def test_a_new_goal_wakes_only_a_project_monitor_watching_status(tmp_path):
    store, monitors, queue, _goal = await setup_monitors(tmp_path)
    await monitors.create(
        "butler", instruction="Tell me about blocks.", project="p", wake_on=["blocked"]
    )
    chat = await store.get(ChatSession, "goal-chat")
    for name, status, reason in (
        ("quiet", ChatGoalStatus.RUNNING, None),
        ("stuck", ChatGoalStatus.BLOCKED, "No export"),
    ):
        await store.create(
            ChatSession(
                id=f"{name}-chat",
                engagement_id="p",
                provider_profile_id=chat.provider_profile_id,
                model="model-a",
                title=name,
            )
        )
        await store.create(
            ChatGoal(
                id=name,
                engagement_id="p",
                session_id=f"{name}-chat",
                objective=name,
                completion_criteria=["done"],
                status=status,
                blocked_reason=reason,
            )
        )
        assert await monitors.tick() == int(name == "stuck")
    assert await _events(queue) == [["blocked or block reason changed"]]


async def test_project_monitor_marks_open_goals_behind_many_ended_ones(tmp_path):
    store, monitors, _queue, goal = await setup_monitors(tmp_path)
    provider = (await store.get(ChatSession, "goal-chat")).provider_profile_id
    records = []
    for index in range(206):
        # The one still running is the newest.
        running = index == 205
        records += [
            ChatSession(
                id=f"chat-{index}",
                engagement_id="p",
                title=f"Goal {index}",
                provider_profile_id=provider,
                model="model-a",
            ),
            ChatGoal(
                id="newest" if running else f"ended-{index}",
                engagement_id="p",
                session_id=f"chat-{index}",
                objective="Work",
                completion_criteria=["Done"],
                status=ChatGoalStatus.RUNNING if running else ChatGoalStatus.CANCELLED,
            ),
        ]
    async with store.transaction() as transaction:
        await transaction.add_all(records)

    listed = (await monitors.targets("butler"))["projects"][0]["goals"]
    assert {row["goal_id"] for row in listed} == {goal.id, "newest"}
    monitor = await monitors.create(
        "butler", instruction="Tell me when one ends.", project="p", request_key="all"
    )
    assert set(monitor.goal_marks) == {goal.id, "newest"}
    await bump(store, "newest", status=ChatGoalStatus.CANCELLED)
    assert await monitors.tick() == 1


@pytest.mark.parametrize("target", [{"goal": "goal"}, {"project": "p"}])
async def test_sub_goal_end_wakes_a_monitor_on_its_parent(tmp_path, target):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    await bump(store, goal.id, child_budget=1)
    child = await ChatGoalService(store).start_child(
        "goal-chat", GoalCreate(objective="Part", completion_criteria=["Done"])
    )
    await monitors.create(
        "butler",
        instruction="Tell me when a sub-goal ends.",
        wake_on=["subgoals"],
        request_key="sub-goal-end",
        **target,
    )
    await bump(store, child.id, status=ChatGoalStatus.RUNNING)
    assert await monitors.tick() == 0
    # Only the child is written; its parent is not.
    await bump(store, child.id, status=ChatGoalStatus.CANCELLED)
    assert await monitors.tick() == 1
    assert "started or ended a sub-goal" in json.dumps(
        (await queue.get("butler")).items[-1]["request"]
    )


@pytest.mark.parametrize("saved_before_upgrade", [False, True])
async def test_completion_held_for_review_wakes_a_monitor(
    tmp_path, saved_before_upgrade
):
    store, monitors, _queue, goal = await setup_monitors(tmp_path)
    monitor = await monitors.create(
        "butler",
        instruction="Tell me when it claims to be done.",
        goal=goal.id,
        wake_on=["completion"],
        request_key="completion",
    )
    await bump(store, goal.id, completion_requires_review=False)
    assert await monitors.tick() == 0  # the setting is no event
    if saved_before_upgrade:
        monitor = await store.get(ButlerMonitor, monitor.id)
        mark = dict(monitor.goal_marks[goal.id])
        mark.pop("awaiting_review", None)
        await store.update(ButlerMonitor, monitor.id, {"goal_marks": {goal.id: mark}})
    await bump(store, goal.id, **_awaiting_review(goal))
    assert await monitors.tick() == 1


def _awaiting_review(goal):
    return {
        "status": ChatGoalStatus.BLOCKED,
        "blocked_reason": "Completion awaits review",
        "metadata": {
            **goal.metadata,
            GOAL_COMPLETION_PROPOSAL_KEY: {"completion_summary": "Done"},
        },
    }


@pytest.mark.parametrize("target", [{"goal": "goal"}, {"project": "p"}])
async def test_marks_saved_before_the_new_fields_do_not_wake_after_an_upgrade(
    tmp_path, target
):
    store, monitors, _queue, goal = await setup_monitors(tmp_path)
    await bump(store, goal.id, child_budget=1)
    child = await ChatGoalService(store).start_child(
        "goal-chat", GoalCreate(objective="Part", completion_criteria=["Done"])
    )
    await bump(store, child.id, status=ChatGoalStatus.CANCELLED)
    await bump(store, goal.id, **_awaiting_review(goal))
    monitor = await monitors.create(
        "butler", instruction="Watch it.", request_key="upgrade", **target
    )
    # What the release before this one saved for the same goal.
    marks = {
        goal_id: {
            key: value
            for key, value in mark.items()
            if key not in {"awaiting_review", "subgoals_ended"}
        }
        for goal_id, mark in monitor.goal_marks.items()
    }
    assert marks[goal.id]["completion"] == [False, goal.completion_requires_review]
    assert marks[goal.id]["subgoals"] == 1
    monitor = await store.update(
        ButlerMonitor,
        monitor.id,
        {"goal_marks": marks},
        expected_revision=monitor.revision,
    )
    await bump(store, goal.id)
    assert await monitors.tick() == 0
    # The pass brought the mark up to date, so the next change counts.
    saved = (await store.get(ButlerMonitor, monitor.id)).goal_marks[goal.id]
    assert (saved["awaiting_review"], saved["subgoals_ended"]) == (True, 1)


async def test_active_monitor_stays_listed_behind_many_ended_ones(tmp_path):
    store, monitors, _queue, goal = await setup_monitors(tmp_path)
    active = await monitors.create(
        "butler", instruction="Long watch.", goal=goal.id, request_key="long-watch"
    )
    async with store.transaction() as transaction:
        await transaction.add_all(
            [
                ButlerMonitor(
                    engagement_id="p",
                    session_id="butler",
                    target_kind="goal",
                    target_project_id="p",
                    target_goal_id=goal.id,
                    target_label="Goal",
                    instruction="Short watch.",
                    status="done",
                    seen_through=utc_now(),
                )
                for _ in range(100)
            ]
        )
    assert [row.id for row in await monitors.thread_monitors("butler")] == [active.id]
    every = await monitors.thread_monitors("butler", include_ended=True)
    assert len(every) == 101 and every[-1].id == active.id


async def test_a_deleted_project_ends_its_monitor_and_frees_the_threads_others(
    tmp_path,
):
    store, _monitors, _queue, goal = await setup_monitors(tmp_path)
    profile_id = (await store.get(ChatSession, "butler")).provider_profile_id
    await store.create(Engagement(id="gone", name="Gone"))
    home = await store.create(
        ChatSession(
            id="home-thread",
            engagement_id="gone",
            provider_profile_id=profile_id,
            model="model-a",
            title="Home",
            metadata={"control_assistant": True},
        )
    )
    # Butler's home threads outlive the project they are about.
    home = home.model_copy(
        update={
            "engagement_id": BUTLER_HOME_PROJECT,
            "metadata": {**home.metadata, "butler_focus_project": "gone"},
        }
    )
    monitors = ButlerMonitorService(store, None)
    watching = [
        await store.create(
            ButlerMonitor(
                engagement_id="p",
                session_id="butler",
                target_kind=kind,
                target_project_id=project,
                target_goal_id=target,
                target_label="target",
                project_label="project",
                instruction="Watch",
                seen_through=utc_now(),
                goal_marks={goal.id: await monitors._mark(goal)} if target else {},
                wake_on=["step"],
            )
        )
        for kind, project, target in (("project", "gone", None), ("goal", "p", goal.id))
    ]
    archived = await store.update(Engagement, "gone", {"status": "archived"})
    await store.delete_archived_engagement("gone", expected_revision=archived.revision)
    await bump(store, goal.id, active_plan_index=1)

    async def thread(model, entity_id):
        return (
            home
            if entity_id == "butler" and model is ChatSession
            else await get(model, entity_id)
        )

    get, woken = store.get, []
    store.get = thread
    monitors.queue = object()

    async def enqueue(_session, _key, changed):
        woken.extend(monitor.id for monitor, _activity in changed)

    monitors._enqueue = enqueue
    assert await monitors.tick() == 1
    assert woken == [watching[1].id]
    ended = await get(ButlerMonitor, watching[0].id)
    assert ended.status == "target_ended"
    assert ended.last_note == "The watched project was deleted."
