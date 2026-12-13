from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import json

import pytest

from tests.v3.test_chat import FakeProvider, _profile
from nebula.v3.butler_monitors import (
    MONITOR_CONTEXT_KIND,
    ButlerMonitorService,
    MonitorError,
)
from nebula.v3.chat import ChatService
from nebula.v3.chat_queue import ChatQueueService
from nebula.v3.domain import (
    ButlerMonitor,
    ChatGoal,
    ChatGoalStatus,
    ChatQueue,
    ChatSession,
    Engagement,
)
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
            status=ChatGoalStatus.RUNNING,
        )
    )
    chat = ChatService(store, provider_factory=lambda _: FakeProvider(profile.id, local=True))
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

    await bump(store, goal.id)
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

    # More activity while the wake waits joins the next one, not a second wake.
    await bump(store, goal.id)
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
    await bump(store, goal.id)
    assert await monitors.tick() == 0


async def test_ended_goal_closes_monitor_without_verdict(tmp_path):
    store, monitors, queue, goal = await setup_monitors(tmp_path)
    monitor = await monitors.create(
        "butler", instruction="Keep me posted.", goal=goal.id, until="target_ends",
        request_key="posted-monitor",
    )
    await bump(store, goal.id, status=ChatGoalStatus.CANCELLED)
    assert await monitors.tick() == 1
    packet = json.loads(
        (await queue.get("butler")).items[0]["request"]["context_attachments"][0]["text"]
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
            provider_profile_id=(await store.get(ChatSession, "butler")).provider_profile_id,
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
        "butler", instruction="Tell me when the report exists.", goal=goal.id,
        request_key="card-goal",
    )
    on_project = await monitors.create(
        "butler", instruction="Keep me posted.", request_key="card-project"
    )
    watching = await monitors.goal_watchers("goal-chat")
    assert [item["id"] for item in watching] == [on_goal.id, on_project.id]
    assert watching[0]["thread_title"] and watching[0]["created_at"]
    await monitors.cancel("butler", on_goal.id)
    assert [item["id"] for item in await monitors.goal_watchers("goal-chat")] == [on_project.id]
    assert await monitors.goal_watchers("no-such-chat") == []
