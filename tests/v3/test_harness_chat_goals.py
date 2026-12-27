"""Core-owned goals on durable harness chats, using an in-process vendor fixture."""

from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import ipaddress
import socket
import time
from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest
import uvicorn

from nebula.v3.api import create_app
from nebula.v3.chat_assistant_config import (
    ChatAssistantConfigPatch,
    update_chat_assistant_config,
)
from nebula.v3.chat_goals import (
    ChatGoalService,
    GoalConversationCreate,
    GoalCreate,
    GoalUpdate,
    GoalWrite,
)
from nebula.v3.chat import ChatCompletionRequest, ChatService
from nebula.v3.chat_queue import ChatQueueService, QueueWrite, runtime_authorization
from nebula.v3.domain import (
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatMessage,
    ChatQueue,
    ChatSession,
    ChatSubagent,
    ChatSubagentStatus,
    ChatTokenUsage,
    ChatTurn,
    ChatTurnStatus,
    HarnessKind,
    HarnessModelOptions,
    HarnessProfile,
    HarnessRuntimeOption,
    HarnessSession,
    HarnessTurn,
    HarnessTurnStatus,
    ToolCall,
    utc_now,
)
from nebula.v3.harnesses import (
    HarnessConfigurationError,
    HarnessEvent,
    HarnessGoalSnapshot,
    HarnessTurnFailedError,
)
from nebula.v3.execution_scope import execution_context
from nebula.v3.host_load import HostLoadGate, HostLoadMonitor, HostLoadSnapshot
from nebula.v3.runtime_coordination import ProjectLease
from nebula.v3.storage import ConflictError
from tests.v3.test_harnesses import FakeConnection, _runtime


async def _wait_for_goal(
    goals: ChatGoalService, session_id: str, status: ChatGoalStatus
) -> None:
    for _ in range(300):
        if (await goals.get(session_id)).status == status:
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"goal did not reach {status.value}")


async def _new_goal(
    goals: ChatGoalService,
    *,
    step_budget: int | None = 2,
    token_budget: int | None = None,
):
    return await goals.create_conversation(
        GoalConversationCreate(
            engagement_id="eng-a",
            backend=ChatBackend.HARNESS,
            harness_profile_id="harness-a",
            model="test-model",
            tools_enabled=False,
            objective="Investigate the project and retain evidence",
            completion_criteria=["The result has evidence"],
            step_budget=step_budget,
            token_budget=token_budget,
        )
    )


@pytest.mark.parametrize(
    "kind",
    [HarnessKind.CODEX_APP_SERVER, HarnessKind.GROK_ACP, HarnessKind.CLAUDE_AGENT_SDK],
)
async def test_goal_conversation_is_atomic_and_supported_for_each_harness(
    tmp_path, kind
):
    store, _engagement, profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
    if kind != profile.kind:
        profile = await store.update(
            HarnessProfile,
            profile.id,
            {"kind": kind},
            expected_revision=profile.revision,
        )
    (
        await store.update(
            HarnessProfile,
            profile.id,
            {
                "capabilities": profile.capabilities.model_copy(
                    update={"models": ["test-model"]}
                )
            },
            expected_revision=profile.revision,
        )
    )
    goals = ChatGoalService(store, runtime)
    created = await _new_goal(goals)
    session = created.session
    harness_session = await store.get(HarnessSession, session.harness_session_id)
    assert session.backend == ChatBackend.HARNESS
    assert harness_session.harness_profile_id == profile.id
    assert harness_session.external_session_id is None
    assert (await goals.get(session.id)).id == created.goal.id
    assert (await store.list_session_entities(ChatMessage, session.id)) == []
    assert (await store.list_session_entities(ChatTurn, session.id)) == []
    with pytest.raises(HarnessConfigurationError):
        (
            await goals.create_conversation(
                GoalConversationCreate(
                    engagement_id="eng-a",
                    backend=ChatBackend.HARNESS,
                    harness_profile_id="harness-a",
                    model="unadvertised",
                    objective="Rejected",
                    completion_criteria=["No partial records"],
                )
            )
        )
    assert len((await store.list_entities(ChatSession))) == 1
    assert len((await store.list_entities(HarnessSession))) == 1


async def test_existing_harness_chat_can_add_goal_and_child_gets_fresh_session(
    tmp_path,
):
    store, engagement, profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
    vendor_session = await runtime.create_session(
        engagement_id=engagement.id,
        profile_id=profile.id,
        model="test-model",
        tools_enabled=False,
    )
    chat = await store.create(
        ChatSession(
            engagement_id=engagement.id,
            backend=ChatBackend.HARNESS,
            harness_profile_id=profile.id,
            harness_session_id=vendor_session.id,
            model="test-model",
            title="Existing project harness chat",
        )
    )
    goals = ChatGoalService(store, runtime)
    parent = await goals.create(
        chat.id,
        GoalCreate(
            objective="Trace the audio path",
            completion_criteria=["Retain a trace"],
            child_budget=1,
        ),
    )
    parent = await goals.write(
        chat.id, GoalWrite(expected_revision=parent.revision, action="start")
    )
    child = await goals.start_child(
        chat.id,
        GoalCreate(
            objective="Inspect packet bounds",
            completion_criteria=["Record the bounds"],
        ),
    )
    child_chat = await store.get(ChatSession, child.session_id)
    child_vendor = await store.get(HarnessSession, child_chat.harness_session_id)
    assert child.parent_goal_id == parent.id
    assert child.status == ChatGoalStatus.DRAFT
    assert child_chat.parent_session_id == chat.id
    assert child_chat.engagement_id == chat.engagement_id
    assert child_vendor.id != vendor_session.id
    assert child_vendor.external_session_id is None
    assert child_vendor.metadata["forked_from_session_id"] == vendor_session.id
    assert (await store.list_session_entities(ChatMessage, child_chat.id)) == []
    assert (await store.list_session_entities(ChatTurn, child_chat.id)) == []
    assert (await goals.get(chat.id)).children_started == 1


async def test_harness_goal_continues_and_pauses_at_step_limit_without_self_completing(
    tmp_path,
):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals)
        started = await goals.write(
            created.session.id,
            GoalWrite(expected_revision=created.goal.revision, action="start"),
        )
        first = await runtime.dispatch_running_goal(
            created.session.id, "Begin the bounded goal"
        )
        assert first
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        goal = await goals.get(created.session.id)
        turns = await store.list_session_entities(ChatTurn, created.session.id)
        assert [turn.goal_id for turn in turns] == [started.id, started.id]
        assert all(turn.status == ChatTurnStatus.COMPLETE for turn in turns)
        assert goal.current_step == 2
        assert goal.usage.total_tokens == 18
        assert goal.blocked_reason == "Goal step budget is exhausted."
        assert goal.completion_summary is None
        assert len(adapter.connections) == 1
        assert "Core-owned Nebula goal" not in adapter.connections[0].prompts[0]
        assert (
            "Core-owned Nebula goal"
            in adapter.connections[0].request.session.metadata["standing_instructions"][
                "text"
            ]
        )
        assert len(adapter.connections[0].prompts) == 2
        await runtime.shutdown()

    (await scenario())


async def test_harness_goal_agent_can_block_only_its_active_core_goal(tmp_path):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=None)
        other = await _new_goal(goals, step_budget=None)
        for item in (created, other):
            (
                await goals.write(
                    item.session.id,
                    GoalWrite(expected_revision=item.goal.revision, action="start"),
                )
            )
        observed: dict = {}

        class BlockingConnection(FakeConnection):
            async def run_turn(
                self, prompt: str, *, model: str, images=None
            ) -> AsyncIterator[HarnessEvent]:
                self.prompts.append(prompt)
                yield HarnessEvent(type="started", external_session_id="blocker")
                session = self.request.session
                observed["tools"] = {
                    tool["name"]
                    for tool in (await runtime._gateway_catalog(session))["tools"]
                }
                observed["cross_goal"] = await runtime._gateway_call(
                    session,
                    "goal.block",
                    {"reason": "Missing worker route", "goal_id": other.goal.id},
                )
                observed["other_before"] = (await goals.get(other.session.id)).status
                observed["blank"] = await runtime._gateway_call(
                    session, "goal.block", {"reason": "   "}
                )
                observed["blocked"] = await runtime._gateway_call(
                    session, "goal.block", {"reason": "Missing worker route"}
                )
                yield HarnessEvent(
                    type="completed", message="Waiting for the worker route"
                )

        async def open_blocking(request):
            connection = BlockingConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_blocking
        assert await runtime.dispatch_running_goal(created.session.id, "Investigate")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.BLOCKED)
        for _ in range(300):
            if not runtime._chat_turn_tasks:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("the blocked turn did not settle")
        assert "goal.block" in observed["tools"]
        assert observed["cross_goal"]["isError"] is True
        assert observed["blank"]["isError"] is True
        assert observed["other_before"] == ChatGoalStatus.RUNNING
        assert observed["blocked"]["isError"] is False
        assert observed["blocked"]["structuredContent"]["status"] == "blocked"
        assert (
            await goals.get(created.session.id)
        ).blocked_reason == "Missing worker route"
        assert (await goals.get(other.session.id)).status == ChatGoalStatus.RUNNING
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 1
        )
        calls = await store.list_session_entities(ToolCall, created.session.id)
        assert [call.tool_name for call in calls] == ["goal.block"]
        assert (
            await runtime.dispatch_running_goal(created.session.id, "Automatic") is None
        )
        await runtime.shutdown()

    (await scenario())


async def test_tool_free_harness_goal_continuations_pause_for_review(tmp_path):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=None)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        assert await runtime.dispatch_running_goal(created.session.id, "Begin work")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        goal = await goals.get(created.session.id)
        assert goal.current_step == 4
        assert "Three automatic goal responses" in (goal.blocked_reason or "")
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 4
        )
        assert len(adapter.connections[0].prompts) == 4
        assert await runtime.reconcile_idle_running_goals() == []
        assert await runtime.reconcile_idle_running_goals() == []
        await runtime.shutdown()

    (await scenario())


async def test_status_read_only_continuations_pause_like_tool_free_ones(tmp_path):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=None)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        reads: list[dict] = []

        class PeerCheckConnection(FakeConnection):
            async def run_turn(
                self, prompt: str, *, model: str, images=None
            ) -> AsyncIterator[HarnessEvent]:
                self.prompts.append(prompt)
                yield HarnessEvent(type="started", external_session_id="status-check")
                item_id = f"status-read-{len(self.prompts)}"
                yield HarnessEvent(
                    type="tool_started",
                    item_id=item_id,
                    item_kind="tool",
                    item_status="running",
                    title="work_list",
                    server_id="nebula",
                    tool_name="work_list",
                )
                # Claude streams the tool input under the vendor name only.
                yield HarnessEvent(
                    type="output_delta",
                    item_id=item_id,
                    item_kind="tool",
                    item_status="streaming",
                    title="mcp__nebula__work_list",
                    stream="tool_input",
                    delta="{}",
                )
                reads.append(
                    await runtime._gateway_call(self.request.session, "work.list", {})
                )
                yield HarnessEvent(
                    type="tool_completed",
                    item_id=item_id,
                    item_kind="tool",
                    item_status="completed",
                    title="work_list",
                    server_id="nebula",
                    tool_name="work_list",
                )
                yield HarnessEvent(
                    type="completed", message="Nothing changed; still blocked."
                )

        async def open_peer_check(request):
            connection = PeerCheckConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_peer_check
        assert await runtime.dispatch_running_goal(created.session.id, "Begin work")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        goal = await goals.get(created.session.id)
        assert goal.current_step == 4
        assert "Status reads such as peer messages" in (goal.blocked_reason or "")
        assert all(read.get("isError") is not True for read in reads)
        calls = await store.list_session_entities(ToolCall, created.session.id)
        assert {call.tool_name for call in calls} == {"work.list"}
        assert len(adapter.connections[0].prompts) == 4
        await runtime.shutdown()

    (await scenario())


async def test_native_tool_activity_resets_harness_goal_continuation_guard(tmp_path):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=None)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )

        class ToolConnection(FakeConnection):
            async def run_turn(
                self, prompt: str, *, model: str, images=None
            ) -> AsyncIterator[HarnessEvent]:
                self.prompts.append(prompt)
                yield HarnessEvent(type="started", external_session_id="native-tool")
                if len(self.prompts) == 3:
                    yield HarnessEvent(
                        type="item_upsert",
                        item_id="command-1",
                        item_kind="command",
                        item_status="completed",
                        title="Inspect inputs",
                    )
                yield HarnessEvent(type="completed", message="Saved analysis")

        async def open_tool(request):
            connection = ToolConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_tool
        assert await runtime.dispatch_running_goal(created.session.id, "Begin work")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        assert (await goals.get(created.session.id)).current_step == 6
        assert len(adapter.connections[0].prompts) == 6
        await runtime.shutdown()

    (await scenario())


async def test_saved_harness_effort_applies_to_goal_resume_and_continuation(tmp_path):
    async def scenario() -> None:
        store, engagement, profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
        (
            await store.update(
                HarnessProfile,
                profile.id,
                {
                    "capabilities": profile.capabilities.model_copy(
                        update={
                            "models": ["test-model"],
                            "model_options": [
                                HarnessModelOptions(
                                    model="test-model",
                                    reasoning_efforts=[
                                        HarnessRuntimeOption(
                                            id="medium", label="Medium"
                                        ),
                                        HarnessRuntimeOption(id="max", label="Max"),
                                    ],
                                    default_reasoning_effort="medium",
                                )
                            ],
                        }
                    )
                },
                expected_revision=profile.revision,
            )
        )
        goals = ChatGoalService(store, runtime)
        created = await goals.create_conversation(
            GoalConversationCreate(
                engagement_id=engagement.id,
                backend=ChatBackend.HARNESS,
                harness_profile_id=profile.id,
                model="test-model",
                harness_reasoning_effort="medium",
                objective="Review the bounded research result",
                completion_criteria=["The result has evidence"],
                step_budget=2,
            )
        )
        session_id = created.session.id
        old_harness_id = created.session.harness_session_id
        started = await goals.write(
            session_id,
            GoalWrite(expected_revision=created.goal.revision, action="start"),
        )
        blocked = await goals.write(
            session_id,
            GoalWrite(
                expected_revision=started.revision,
                action="block",
                reason="Waiting for a settings change",
            ),
        )
        chat = await store.get(ChatSession, session_id)
        (
            await update_chat_assistant_config(
                store,
                chat,
                ChatAssistantConfigPatch(harness_reasoning_effort="max"),
                expected_revision=chat.revision,
            )
        )
        assert (await goals.get(session_id)).status == ChatGoalStatus.BLOCKED
        assert (
            await store.get(ChatSession, session_id)
        ).harness_session_id == old_harness_id
        assert (await store.get(HarnessSession, old_harness_id)).metadata[
            "runtime_options"
        ]["reasoning_effort"] == "medium"

        (
            await goals.write(
                session_id,
                GoalWrite(expected_revision=blocked.revision, action="resume"),
            )
        )
        assert await runtime.dispatch_running_goal(session_id, "Resume this goal")
        await _wait_for_goal(goals, session_id, ChatGoalStatus.PAUSED)
        chat = await store.get(ChatSession, session_id)
        assert chat.harness_session_id != old_harness_id
        assert (await store.get(HarnessSession, chat.harness_session_id)).metadata[
            "runtime_options"
        ]["reasoning_effort"] == "max"
        turns = await store.list_session_entities(ChatTurn, session_id)
        assert len(turns) == 2
        assert all(turn.goal_id == created.goal.id for turn in turns)
        assert [
            turn.request_snapshot["harness_runtime_options"]["reasoning_effort"]
            for turn in turns
        ] == ["max", "max"]
        await runtime.shutdown()

    (await scenario())


async def test_native_goal_status_survives_turn_end_beside_core_goal(tmp_path):
    class NativeGoalConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            self.prompts.append(prompt)
            yield HarnessEvent(type="started", external_session_id="vendor-native-goal")
            yield HarnessEvent(
                type="item_upsert",
                item_id="native-goal",
                item_kind="goal",
                item_status="completed",
                title="Native goal",
                goal=HarnessGoalSnapshot(objective="Harness review", status="complete"),
            )
            yield HarnessEvent(type="completed", message="Native review finished")

    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        async def open_native(request):
            connection = NativeGoalConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_native
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=1)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(
            created.session.id, "Complete a native review"
        )
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        native = await runtime.session_activity(created.session.harness_session_id)
        assert native.goal is not None
        assert native.goal.status == "complete"
        assert native.goal.objective == "Harness review"
        assert (await goals.get(created.session.id)).completion_summary is None
        await runtime.shutdown()

    (await scenario())


async def test_competing_dispatches_claim_only_one_harness_goal_turn(tmp_path):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=1)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        results = await asyncio.wait_for(
            asyncio.gather(
                runtime.dispatch_running_goal(created.session.id, "Begin once"),
                runtime.dispatch_running_goal(created.session.id, "Begin once"),
            ),
            timeout=15,
        )
        await asyncio.wait_for(
            _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED),
            timeout=10,
        )
        assert len([result for result in results if result]) == 1
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 1
        )
        assert (
            len((await store.list_session_entities(ChatMessage, created.session.id)))
            == 2
        )
        await asyncio.wait_for(runtime.shutdown(), timeout=10)

    (await scenario())


async def test_slow_goal_dispatch_does_not_hold_back_other_idle_goals(tmp_path):
    # After a deployment the idle-goal pass may start many goals at once, and
    # on a busy database each start can take a minute. A goal later in the
    # pass must not wait for an earlier goal's slow start.
    store, _engagement, _profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
    goals = ChatGoalService(store, runtime)
    slow, fast = (await _new_goal(goals), await _new_goal(goals))
    for created in (slow, fast):
        await goals.write(
            created.session.id,
            GoalWrite(expected_revision=created.goal.revision, action="start"),
        )
    release_slow = asyncio.Event()
    fast_started = asyncio.Event()

    async def dispatch(session_id: str, instruction: str) -> str:
        if session_id == slow.session.id:
            await release_slow.wait()
        else:
            fast_started.set()
        return "turn-" + session_id

    runtime.dispatch_running_goal = dispatch
    try:
        assert await runtime.reconcile_idle_running_goals() == []
        second = asyncio.create_task(runtime.reconcile_idle_running_goals())
        await asyncio.wait_for(fast_started.wait(), timeout=5)
        release_slow.set()
        assert sorted(await second) == sorted([slow.goal.id, fast.goal.id])
        counted = {
            item["operation"]: item["count"]
            for item in store.database.performance.snapshot()["operations"]
        }
        assert counted["goal_reconcile.harness.awaiting_second_pass"] == 2
        assert counted["goal_reconcile.harness.continued"] == 2
    finally:
        release_slow.set()
        await runtime.shutdown()
        await store.event_history.close()
        await store.database.dispose()


async def test_goal_whose_turn_completed_under_an_earlier_owner_continues_at_once(
    tmp_path,
):
    # A deployment evicted the worker after a goal turn completed but before
    # its settle started the next turn. Only the idle-goal pass of the new
    # owner can continue the goal; it must not wait a second pass for a
    # settle that died with the earlier process. A turn the current owner
    # completed still waits, so its own settle wins.
    store, _engagement, _profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
    goals = ChatGoalService(store, runtime)
    lease = ProjectLease("eng-a", "runtime-new", 5)
    earlier, current = (await _new_goal(goals), await _new_goal(goals))
    for created, token in ((earlier, 4), (current, 5)):
        await goals.write(
            created.session.id,
            GoalWrite(expected_revision=created.goal.revision, action="start"),
        )
        await store.create(
            ChatTurn(
                engagement_id="eng-a",
                session_id=created.session.id,
                goal_id=created.goal.id,
                backend=ChatBackend.HARNESS,
                model="test-model",
                status=ChatTurnStatus.COMPLETE,
                created_runtime_id="runtime-old" if token == 4 else "runtime-new",
                created_fencing_token=token,
            )
        )
    dispatched: list[str] = []

    async def dispatch(session_id: str, instruction: str) -> str:
        dispatched.append(session_id)
        return "turn-" + session_id

    runtime.dispatch_running_goal = dispatch
    try:
        with execution_context(lease):
            assert await runtime.reconcile_idle_running_goals() == [earlier.goal.id]
            assert dispatched == [earlier.session.id]
            assert await runtime.reconcile_idle_running_goals() == [
                earlier.goal.id,
                current.goal.id,
            ]
    finally:
        await runtime.shutdown()
        await store.event_history.close()
        await store.database.dispose()


async def test_goal_owed_posted_subagent_reports_continues_at_once(tmp_path):
    # The goal turn completed while a subagent worked. Its report was posted
    # when it finished, and that delivery's one attempt to continue the goal
    # did not start a turn (a busy database, a concurrent writer, or its
    # process ended). The report has not reached the harness, so the idle
    # pass continues the goal at once. A goal
    # whose harness already received its reports waits the second pass.
    store, _engagement, _profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
    goals = ChatGoalService(store, runtime)
    owed, received = (await _new_goal(goals), await _new_goal(goals))
    for created in (owed, received):
        await goals.write(
            created.session.id,
            GoalWrite(expected_revision=created.goal.revision, action="start"),
        )
        turn = await store.create(
            ChatTurn(
                engagement_id="eng-a",
                session_id=created.session.id,
                goal_id=created.goal.id,
                backend=ChatBackend.HARNESS,
                model="test-model",
                status=ChatTurnStatus.COMPLETE,
            )
        )
        await store.create(
            ChatSubagent(
                engagement_id="eng-a",
                parent_session_id=created.session.id,
                parent_turn_id=turn.id,
                parent_backend=ChatBackend.HARNESS,
                child_session_id="child-" + created.session.id,
                name="Worker",
                task="Inspect the evidence",
                status=ChatSubagentStatus.COMPLETED,
                finished_at=utc_now(),
                result="Done.",
                result_message_id="report-" + created.session.id,
                reported_at=None if created is owed else utc_now(),
            )
        )
    dispatched: list[str] = []

    async def dispatch(session_id: str, instruction: str) -> str:
        dispatched.append(session_id)
        return "turn-" + session_id

    runtime.dispatch_running_goal = dispatch
    try:
        assert await runtime.reconcile_idle_running_goals() == [owed.goal.id]
        assert dispatched == [owed.session.id]
        assert await runtime.reconcile_idle_running_goals() == [
            owed.goal.id,
            received.goal.id,
        ]
    finally:
        await runtime.shutdown()
        await store.event_history.close()
        await store.database.dispose()


async def test_queued_operator_follow_up_takes_priority_over_goal_dispatch(tmp_path):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=1)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        queue = await store.create(
            ChatQueue(
                id="chat-queue-" + created.session.id,
                engagement_id=created.session.engagement_id,
                session_id=created.session.id,
                items=[{"id": "follow-up", "status": "queued"}],
            )
        )
        assert (
            await runtime.dispatch_running_goal(created.session.id, "Automatic work")
            is None
        )
        assert await runtime.reconcile_idle_running_goals() == []
        assert await runtime.reconcile_idle_running_goals() == []
        assert (await store.list_session_entities(ChatTurn, created.session.id)) == []
        (
            await store.update(
                ChatQueue, queue.id, {"items": []}, expected_revision=queue.revision
            )
        )
        assert await runtime.reconcile_idle_running_goals() == []
        assert await runtime.reconcile_idle_running_goals() == [created.goal.id]
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        await runtime.shutdown()

    (await scenario())


async def test_reviewed_follow_up_releases_completed_harness_goal_handoff(tmp_path):
    async def scenario() -> None:
        store, _engagement, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        class WaitingConnection(FakeConnection):
            async def run_turn(
                self, prompt: str, *, model: str, images=None
            ) -> AsyncIterator[HarnessEvent]:
                async for event in super().run_turn(prompt, model=model, images=images):
                    yield event
                    if event.type == "started" and len(self.prompts) == 1:
                        first_started.set()
                        await release_first.wait()

        async def open_waiting(request):
            connection = WaitingConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_waiting
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=2)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        assert await runtime.dispatch_running_goal(created.session.id, "First work")
        await asyncio.wait_for(first_started.wait(), timeout=5)

        queue_service = ChatQueueService(store, None, runtime)
        queued = await queue_service.write(
            created.session.id,
            QueueWrite(
                action="enqueue",
                expected_revision=0,
                idempotency_key="while-first-turn-runs",
                request=ChatCompletionRequest(
                    backend="harness",
                    harness_profile_id=profile.id,
                    engagement_id=created.session.engagement_id,
                    session_id=created.session.id,
                    model=created.session.model,
                    messages=[{"role": "user", "content": "Queued operator follow-up"}],
                    include_knowledge=False,
                ),
            ),
        )
        release_first.set()
        for _ in range(300):
            turns = await store.list_session_entities(ChatTurn, created.session.id)
            if (
                turns
                and turns[0].status == ChatTurnStatus.COMPLETE
                and not runtime._chat_turn_tasks
            ):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("first harness goal turn did not settle")
        assert (await goals.get(created.session.id)).status == ChatGoalStatus.RUNNING
        assert len(turns) == 1
        assert (await queue_service.get(created.session.id)).items[0][
            "status"
        ] == "queued"

        # A successful turn updates profile health evidence and its revision.
        # That bookkeeping alone no longer parks the queued request (a
        # deliberate contract change: only security-relevant runtime fields do).
        # Here the operator also changes the harness permissions, so the queued
        # request must be reviewed, while the goal resumes.
        current = await store.get(HarnessProfile, profile.id)
        assert current.revision > queued.items[0]["profile_revision"]
        assert (
            runtime_authorization(current) == queued.items[0]["profile_authorization"]
        )
        (
            await store.update(
                HarnessProfile,
                profile.id,
                {"permission_mode": "unrestricted"},
                expected_revision=current.revision,
            )
        )
        await queue_service.step((await queue_service.get(created.session.id)))
        reviewed = await queue_service.get(created.session.id)
        assert reviewed.paused
        assert reviewed.items[0]["status"] == "needs_review"
        assert await runtime.reconcile_idle_running_goals() == []
        assert await runtime.reconcile_idle_running_goals() == [created.goal.id]
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 2
        )
        # The permission change reopens the vendor thread at the next turn.
        assert len(adapter.connections) == 2
        assert len(adapter.connections[0].prompts) == 1
        assert len(adapter.connections[1].prompts) == 1
        assert "Queued operator follow-up" not in adapter.connections[1].prompts[0]
        assert (await queue_service.get(created.session.id)).items[0][
            "status"
        ] == "needs_review"
        await runtime.shutdown()

    (await scenario())


async def test_late_subagent_report_resumes_parked_harness_goal_once(tmp_path):
    async def scenario() -> None:
        store, engagement, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        chat = ChatService(store)
        runtime.bind_provider_subagents(chat.subagents)
        chat.subagents.bind_harness_runtime(runtime)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        _session, parent_turn, harness_turn = await runtime.prepare_chat(
            engagement_id=engagement.id,
            profile_id=profile.id,
            model="test-model",
            prompt="Delegate and wait for a report",
            chat_session_id=created.session.id,
            goal_id=created.goal.id,
            harness_session_id=None,
            mcp_server_ids=None,
            include_knowledge=False,
        )
        child_chat = await store.create(
            ChatSession(
                engagement_id=engagement.id,
                backend=ChatBackend.PROVIDER,
                provider_profile_id="provider-fixture",
                model="fixture",
                parent_session_id=created.session.id,
                title="Child report",
            )
        )
        subagent = await store.create(
            ChatSubagent(
                engagement_id=engagement.id,
                parent_session_id=created.session.id,
                parent_turn_id=parent_turn.id,
                parent_backend=ChatBackend.HARNESS,
                child_session_id=child_chat.id,
                name="Packet reviewer",
                task="Inspect bounds",
            )
        )
        (await runtime.start_chat_turn(harness_turn.id))
        # The task leaves _chat_turn_tasks before its turn settles the goal;
        # wait for the whole task so the report below really arrives late.
        await asyncio.wait_for(runtime._chat_turn_tasks[harness_turn.id], 10)
        assert (
            await store.get(ChatTurn, parent_turn.id)
        ).status == ChatTurnStatus.COMPLETE
        assert (await goals.get(created.session.id)).status == ChatGoalStatus.RUNNING
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 1
        )
        subagent = await store.update(
            ChatSubagent,
            subagent.id,
            {
                "status": ChatSubagentStatus.COMPLETED,
                "finished_at": utc_now(),
                "result": "Packet lengths were checked.",
            },
            expected_revision=subagent.revision,
        )
        await chat.subagents.deliver_pending(created.session.id)
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 2
        )
        assert (
            await store.get(ChatSubagent, subagent.id)
        ).result_message_id is not None
        assert "Subagent reports are ready" in adapter.connections[0].prompts[-1]
        await chat.subagents.deliver_pending(created.session.id)
        turns = await store.list_session_entities(ChatTurn, created.session.id)
        assert [turn.status for turn in turns] == [ChatTurnStatus.COMPLETE] * 2
        await runtime.shutdown()
        await chat.shutdown()

    (await scenario())


async def test_a_report_that_starts_the_next_goal_turn_is_not_paused_by_the_last(
    tmp_path,
):
    """A finished turn's cleanup can start the goal's next turn before it settles.

    That newer turn holds the goal's claim. The older turn's settle must leave
    the goal to it instead of pausing the goal, and its claim, mid-turn.
    """

    async def scenario() -> None:
        store, engagement, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        chat = ChatService(store)
        runtime.bind_provider_subagents(chat.subagents)
        chat.subagents.bind_harness_runtime(runtime)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=2)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        _session, parent_turn, harness_turn = await runtime.prepare_chat(
            engagement_id=engagement.id,
            profile_id=profile.id,
            model="test-model",
            prompt="Delegate and wait for a report",
            chat_session_id=created.session.id,
            goal_id=created.goal.id,
            harness_session_id=None,
            mcp_server_ids=None,
            include_knowledge=False,
        )
        child_chat = await store.create(
            ChatSession(
                engagement_id=engagement.id,
                backend=ChatBackend.PROVIDER,
                provider_profile_id="provider-fixture",
                model="fixture",
                parent_session_id=created.session.id,
                title="Child report",
            )
        )
        # The child finishes while the parent turn runs, so the parent turn's
        # own cleanup posts the report and starts the goal's second turn.
        (
            await store.create(
                ChatSubagent(
                    engagement_id=engagement.id,
                    parent_session_id=created.session.id,
                    parent_turn_id=parent_turn.id,
                    parent_backend=ChatBackend.HARNESS,
                    child_session_id=child_chat.id,
                    name="Packet reviewer",
                    task="Inspect bounds",
                    status=ChatSubagentStatus.COMPLETED,
                    finished_at=utc_now(),
                    result="Packet lengths were checked.",
                )
            )
        )
        second_started = asyncio.Event()
        release_second = asyncio.Event()
        original_open = adapter.open

        async def open_connection(request):
            connection = await original_open(request)
            run_turn = connection.run_turn

            async def gated_run_turn(prompt, *, model, images=None):
                if "Subagent reports are ready" in prompt:
                    second_started.set()
                    await release_second.wait()
                async for event in run_turn(prompt, model=model, images=images):
                    yield event

            connection.run_turn = gated_run_turn  # type: ignore[method-assign]
            return connection

        adapter.open = open_connection  # type: ignore[method-assign]
        (await runtime.start_chat_turn(harness_turn.id))
        first = runtime._chat_turn_tasks[harness_turn.id]
        await asyncio.wait_for(second_started.wait(), 10)
        await asyncio.wait_for(first, 10)

        # The first turn has fully settled while the second one runs.
        goal = await goals.get(created.session.id)
        turns = await store.list_session_entities(ChatTurn, created.session.id)
        assert len(turns) == 2
        assert goal.status == ChatGoalStatus.RUNNING
        assert goal.execution_claim_id == turns[1].id

        release_second.set()
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        goal = await goals.get(created.session.id)
        assert goal.blocked_reason == "Goal step budget is exhausted."
        turns = await store.list_session_entities(ChatTurn, created.session.id)
        assert [turn.status for turn in turns] == [ChatTurnStatus.COMPLETE] * 2
        await runtime.shutdown()
        await chat.shutdown()

    (await scenario())


@pytest.mark.parametrize("emit_zero_usage", [False, True])
async def test_harness_token_limit_requires_reported_usage_and_pauses_when_missing(
    tmp_path, emit_zero_usage
):
    class NoUsageConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            self.prompts.append(prompt)
            yield HarnessEvent(type="started", external_session_id="vendor-no-usage")
            if emit_zero_usage:
                yield HarnessEvent(type="usage", usage=ChatTokenUsage())
            yield HarnessEvent(type="completed", message="A saved answer without usage")

    async def scenario() -> None:
        store, _engagement, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        with pytest.raises(ConflictError, match="does not report token usage"):
            (await _new_goal(goals, token_budget=20))
        profile = await store.get(HarnessProfile, profile.id)
        (
            await store.update(
                HarnessProfile,
                profile.id,
                {
                    "capabilities": profile.capabilities.model_copy(
                        update={"detailed_usage": True}
                    )
                },
                expected_revision=profile.revision,
            )
        )

        async def open_without_usage(request):
            connection = NoUsageConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_without_usage
        created = await _new_goal(goals, token_budget=20)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(
            created.session.id, "Work within the token limit"
        )
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        goal = await goals.get(created.session.id)
        assert goal.metadata["usage_unknown"] is True
        assert "usage was unavailable" in (goal.blocked_reason or "")
        with pytest.raises(ConflictError, match="remove the token limit"):
            (
                await goals.write(
                    created.session.id,
                    GoalWrite(expected_revision=goal.revision, action="resume"),
                )
            )
        updated = await goals.update(
            created.session.id,
            GoalUpdate(
                expected_revision=goal.revision,
                objective=goal.objective,
                completion_criteria=goal.completion_criteria,
                plan=goal.plan,
                step_budget=goal.step_budget,
                token_budget=None,
            ),
        )
        assert updated.token_budget is None
        await runtime.shutdown()

    (await scenario())


async def test_failed_harness_turn_pauses_goal_until_explicit_resume(tmp_path):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, _adapter, runtime = await _runtime(
            tmp_path, fail=True
        )
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(created.session.id, "Try once")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 1
        )
        assert (await store.list_session_entities(ChatTurn, created.session.id))[
            0
        ].status != ChatTurnStatus.COMPLETE
        goal = await goals.get(created.session.id)
        assert "uncertain transport loss" in (goal.blocked_reason or "")
        await runtime.shutdown()

    (await scenario())


async def test_stale_goal_dispatch_preserves_operator_resume(tmp_path, monkeypatch):
    store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)
    goals = ChatGoalService(store, runtime)
    created = await goals.create_conversation(
        GoalConversationCreate(
            engagement_id="eng-a",
            backend=ChatBackend.HARNESS,
            harness_profile_id="harness-a",
            model="test-model",
            tools_enabled=False,
            objective="Summarize a synthetic meeting agenda",
            completion_criteria=["Save a short summary"],
            step_budget=1,
        )
    )
    session_id = created.session.id
    await goals.write(
        session_id, GoalWrite(expected_revision=created.goal.revision, action="start")
    )

    original_get = ChatGoalService.get
    original_prepare = runtime.prepare_chat
    resumed = None

    async def prepare_during_pause(**kwargs):
        nonlocal resumed
        running = await original_get(goals, session_id)
        paused = await goals.write(
            session_id, GoalWrite(expected_revision=running.revision, action="pause")
        )

        async def read_paused_then_resume(service, requested_id):
            nonlocal resumed
            observed = await original_get(service, requested_id)
            if requested_id == session_id and resumed is None:
                monkeypatch.setattr(ChatGoalService, "get", original_get)
                assert observed.status == ChatGoalStatus.PAUSED
                resumed = await goals.write(
                    session_id,
                    GoalWrite(expected_revision=paused.revision, action="resume"),
                )
            return observed

        monkeypatch.setattr(ChatGoalService, "get", read_paused_then_resume)
        return await original_prepare(**kwargs)

    monkeypatch.setattr(runtime, "prepare_chat", prepare_during_pause)
    try:
        dispatched = await runtime.dispatch_running_goal(
            session_id, "Summarize the agenda"
        )
        assert dispatched is None
        assert resumed is not None
        saved = await goals.get(session_id)
        assert saved.status == ChatGoalStatus.RUNNING
        assert saved.revision == resumed.revision
        assert saved.execution_claim_id is None
        assert await store.list_session_entities(ChatTurn, session_id) == []
        assert adapter.connections == []

        monkeypatch.setattr(runtime, "prepare_chat", original_prepare)
        assert await runtime.reconcile_idle_running_goals() == []
        assert await runtime.reconcile_idle_running_goals() == [created.goal.id]
        await _wait_for_goal(goals, session_id, ChatGoalStatus.PAUSED)
        turns = await store.list_session_entities(ChatTurn, session_id)
        assert len(turns) == 1
        assert turns[0].status == ChatTurnStatus.COMPLETE
        assert len(adapter.connections) == 1
        assert len(adapter.connections[0].prompts) == 1
    finally:
        await runtime.shutdown()


async def test_inflight_harness_resume_survives_idle_reconciliation(
    tmp_path, monkeypatch
):
    store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(
        tmp_path, fail=True
    )
    goals = ChatGoalService(store, runtime)
    created = await _new_goal(goals, step_budget=2)
    session_id = created.session.id
    await goals.write(
        session_id,
        GoalWrite(expected_revision=created.goal.revision, action="start"),
    )
    assert await runtime.dispatch_running_goal(session_id, "Try once")
    await _wait_for_goal(goals, session_id, ChatGoalStatus.PAUSED)
    async with asyncio.timeout(5):
        while runtime._chat_turn_tasks:
            await asyncio.sleep(0.01)
    previous_turns = await store.list_session_entities(ChatTurn, session_id)
    assert len(previous_turns) == 1
    assert previous_turns[0].status != ChatTurnStatus.COMPLETE

    old_session_id = (await store.get(ChatSession, session_id)).harness_session_id
    assert old_session_id
    await runtime.close_session(old_session_id)
    adapter.fail = False
    paused = await goals.get(session_id)

    preparation_bound = asyncio.Event()
    release_preparation = asyncio.Event()
    original_bind = runtime._bind_session_agent_messaging

    async def hold_after_harness_binding(session, enabled):
        bound = await original_bind(session, enabled)
        preparation_bound.set()
        await release_preparation.wait()
        return bound

    monkeypatch.setattr(
        runtime, "_bind_session_agent_messaging", hold_after_harness_binding
    )

    class AvailableFixtureHost(HostLoadMonitor):
        def cached(self):
            return self.sample()

        def sample(self):
            return HostLoadSnapshot(
                sampled_at=time.monotonic(),
                cpu_capacity=4,
                cpu_ratio=0.0,
                memory_available_ratio=1.0,
                busy=False,
                reason=None,
                measurements_available=True,
            )

    token = "synthetic-goal-resume-fixture"
    app = create_app(
        store,
        auth_token=token,
        harness_runtime_service=runtime,
        execution_data_root=tmp_path,
        host_load_gate=HostLoadGate(AvailableFixtureHost()),
    )
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))
        host = probe.getsockname()[0]
    assert not ipaddress.ip_address(host).is_loopback
    listener = socket.socket()
    listener.bind((host, 0))
    listener.listen()
    origin = f"http://{host}:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(15):
            while not server.started:
                if server_task.done():
                    await server_task
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(
            base_url=origin, trust_env=False, timeout=20
        ) as client:
            headers = {"Authorization": f"Bearer {token}"}
            unauthorized = await client.get(f"/api/v1/chat/sessions/{session_id}/goal")
            assert unauthorized.status_code == 401
            resume_request = asyncio.create_task(
                client.post(
                    f"/api/v1/chat/sessions/{session_id}/goal/actions",
                    headers=headers,
                    json={"expected_revision": paused.revision, "action": "resume"},
                )
            )
            try:
                await asyncio.wait_for(preparation_bound.wait(), timeout=10)
                rebound = await store.get(ChatSession, session_id)
                assert rebound.harness_session_id != old_session_id
                assert len(await store.list_session_entities(ChatTurn, session_id)) == 1
                assert await runtime.reconcile_idle_running_goals() == []
                assert await runtime.reconcile_idle_running_goals() == []
                in_flight = await client.get(
                    f"/api/v1/chat/sessions/{session_id}/goal", headers=headers
                )
                assert in_flight.status_code == 200
                assert in_flight.json()["status"] == "running"
            finally:
                release_preparation.set()
            response = await asyncio.wait_for(resume_request, timeout=10)
            assert response.status_code == 200, response.text
            assert response.json()["current_step"] == 2
            turns = await store.list_session_entities(ChatTurn, session_id)
            assert len(turns) == 2
            new_turn = next(turn for turn in turns if turn.id != previous_turns[0].id)
            assert new_turn.goal_id == created.goal.id
            assert new_turn.harness_turn_id
            assert (
                await store.get(HarnessTurn, new_turn.harness_turn_id)
            ).chat_turn_id == new_turn.id
            await _wait_for_goal(goals, session_id, ChatGoalStatus.PAUSED)
            async with asyncio.timeout(5):
                while runtime._chat_turn_tasks:
                    await asyncio.sleep(0.01)
            print(f"disposable authenticated LAN Core: {origin}; goal turn saved")
    finally:
        release_preparation.set()
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=15)
        listener.close()


async def test_model_capacity_continues_goal_once_from_saved_state(tmp_path):
    attempts = 0

    class CapacityOnceConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            nonlocal attempts
            attempts += 1
            self.prompts.append(prompt)
            yield HarnessEvent(
                type="started",
                external_session_id="capacity-session",
                external_turn_id=f"capacity-turn-{attempts}",
            )
            yield HarnessEvent(
                type="usage",
                usage=ChatTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            )
            if attempts == 1:
                raise HarnessTurnFailedError(
                    "Selected model is at capacity. Please try a different model.",
                    reason_code="dependency_unavailable",
                    vendor_error_info="serverOverloaded",
                )
            yield HarnessEvent(type="completed", message="Recovered goal result")

    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        async def open_capacity(request):
            connection = CapacityOnceConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_capacity
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=2)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(created.session.id, "Begin work")
        async with asyncio.timeout(10):
            while True:
                turns = await store.list_session_entities(ChatTurn, created.session.id)
                if (
                    len(turns) == 2
                    and turns[-1].status == ChatTurnStatus.COMPLETE
                    and (await goals.get(created.session.id)).status
                    == ChatGoalStatus.PAUSED
                ):
                    break
                await asyncio.sleep(0.01)
        assert attempts == 2
        assert turns[0].status == ChatTurnStatus.INTERRUPTED
        retry = await store.get(HarnessTurn, turns[1].harness_turn_id)
        assert retry.metadata["automatic_capacity_retry_attempt"] == 1
        assert retry.metadata["retry_of_turn_id"] == turns[0].harness_turn_id
        assert "Read the current goal" in retry.metadata["user_prompt"]
        assert (await goals.get(created.session.id)).current_step == 2
        await runtime.shutdown()

    (await scenario())


async def test_repeated_model_capacity_pauses_without_retry_loop(tmp_path):
    attempts = 0

    class CapacityConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            nonlocal attempts
            attempts += 1
            yield HarnessEvent(
                type="started",
                external_session_id="capacity-session",
                external_turn_id=f"capacity-turn-{attempts}",
            )
            yield HarnessEvent(
                type="usage",
                usage=ChatTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            )
            raise HarnessTurnFailedError(
                "Selected model is at capacity. Please try a different model.",
                reason_code="dependency_unavailable",
                vendor_error_info="serverOverloaded",
            )

    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        async def open_capacity(request):
            connection = CapacityConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_capacity
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=None)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(created.session.id, "Begin work")
        async with asyncio.timeout(10):
            while True:
                turns = await store.list_session_entities(ChatTurn, created.session.id)
                if (
                    len(turns) == 2
                    and all(t.status == ChatTurnStatus.INTERRUPTED for t in turns)
                    and (await goals.get(created.session.id)).status
                    == ChatGoalStatus.PAUSED
                ):
                    break
                await asyncio.sleep(0.01)
        assert attempts == 2
        assert "at capacity" in (
            (await goals.get(created.session.id)).blocked_reason or ""
        )
        await runtime.shutdown()

    (await scenario())


async def test_capacity_continuation_uses_completed_tool_receipt(tmp_path):
    attempts = 0

    class CompletedToolConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            nonlocal attempts
            attempts += 1
            self.prompts.append(prompt)
            yield HarnessEvent(
                type="started",
                external_session_id="tool-session",
                external_turn_id=f"tool-turn-{attempts}",
            )
            yield HarnessEvent(
                type="usage",
                usage=ChatTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            )
            if attempts == 1:
                yield HarnessEvent(
                    type="tool_started",
                    server_id="codex",
                    tool_name="read",
                    item_id="recorded-tool",
                    item_kind="tool",
                    payload={"arguments": {}},
                )
                yield HarnessEvent(
                    type="tool_completed",
                    server_id="codex",
                    tool_name="read",
                    item_id="recorded-tool",
                    item_kind="tool",
                    payload={"result": "saved receipt"},
                )
                raise HarnessTurnFailedError(
                    "Selected model is at capacity. Please try a different model.",
                    reason_code="dependency_unavailable",
                    vendor_error_info="serverOverloaded",
                )
            yield HarnessEvent(type="completed", message="Continued after receipt")

    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        async def open_connection(request):
            connection = CompletedToolConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_connection
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=2)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(created.session.id, "Begin work")
        async with asyncio.timeout(10):
            while True:
                turns = await store.list_session_entities(ChatTurn, created.session.id)
                if len(turns) == 2 and turns[-1].status == ChatTurnStatus.COMPLETE:
                    break
                await asyncio.sleep(0.01)
        first = await store.get(HarnessTurn, turns[0].harness_turn_id)
        assert attempts == 2
        assert len(first.tool_call_ids) == 1
        assert (
            await store.get(ToolCall, first.tool_call_ids[0])
        ).status.value == "complete"
        assert (
            "Do not repeat a completed action"
            in (await store.get(HarnessTurn, turns[1].harness_turn_id)).metadata[
                "user_prompt"
            ]
        )
        await runtime.shutdown()

    (await scenario())


async def test_capacity_after_completed_write_stays_paused(tmp_path):
    attempts = 0

    class CompletedWriteConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            nonlocal attempts
            attempts += 1
            yield HarnessEvent(
                type="started",
                external_session_id="write-session",
                external_turn_id="write-turn",
            )
            yield HarnessEvent(
                type="usage",
                usage=ChatTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            )
            yield HarnessEvent(
                type="tool_started",
                server_id="codex",
                tool_name="commandExecution",
                item_id="recorded-write",
                item_kind="tool",
                payload={"arguments": {"command": "fixture"}},
            )
            yield HarnessEvent(
                type="tool_completed",
                server_id="codex",
                tool_name="commandExecution",
                item_id="recorded-write",
                item_kind="tool",
                payload={"result": "saved receipt"},
            )
            raise HarnessTurnFailedError(
                "Selected model is at capacity. Please try a different model.",
                reason_code="dependency_unavailable",
                vendor_error_info="serverOverloaded",
            )

    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        async def open_connection(request):
            connection = CompletedWriteConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_connection
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=2)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(created.session.id, "Begin work")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        await asyncio.sleep(0.1)
        turns = await store.list_session_entities(ChatTurn, created.session.id)
        first = await store.get(HarnessTurn, turns[0].harness_turn_id)
        assert attempts == 1
        assert len(turns) == 1
        assert (
            await store.get(ToolCall, first.tool_call_ids[0])
        ).status.value == "complete"
        await runtime.shutdown()

    (await scenario())


async def test_capacity_with_unresolved_native_effect_stays_paused(tmp_path):
    attempts = 0

    class UncertainCommandConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            nonlocal attempts
            attempts += 1
            yield HarnessEvent(
                type="started",
                external_session_id="command-session",
                external_turn_id="command-turn",
            )
            yield HarnessEvent(
                type="item_upsert",
                item_id="unresolved-command",
                item_kind="command",
                item_status="running",
                title="Command",
            )
            raise HarnessTurnFailedError(
                "Selected model is at capacity. Please try a different model.",
                reason_code="dependency_unavailable",
                vendor_error_info="serverOverloaded",
            )

    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        async def open_connection(request):
            connection = UncertainCommandConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_connection
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=2)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(created.session.id, "Begin work")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        await asyncio.sleep(0.1)
        assert attempts == 1
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 1
        )
        await runtime.shutdown()

    (await scenario())


@pytest.mark.parametrize(
    "message",
    [
        "This content was flagged for possible cybersecurity risk.",
        "Selected model is at capacity. Cybersecurity policy denied this request.",
    ],
)
async def test_cyber_policy_refusal_does_not_route_or_retry_goal(tmp_path, message):
    attempts = 0

    class CyberRefusalConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            nonlocal attempts
            attempts += 1
            yield HarnessEvent(
                type="started",
                external_session_id="cyber-session",
                external_turn_id=f"cyber-turn-{attempts}",
            )
            raise HarnessTurnFailedError(
                message,
                reason_code="permission_denied",
                vendor_error_info="cyberPolicy",
            )

    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        async def open_refusal(request):
            connection = CyberRefusalConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_refusal
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=None)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(created.session.id, "Begin work")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        turns = await store.list_session_entities(ChatTurn, created.session.id)
        assert len(turns) == 1
        assert attempts == 1
        failed = await store.get(HarnessTurn, turns[0].harness_turn_id)
        assert failed.metadata["diagnostic_reason_code"] == "permission_denied"
        assert failed.metadata["diagnostic"]["vendor_error_info"] == "cyberPolicy"
        assert message in ((await goals.get(created.session.id)).blocked_reason or "")
        await runtime.shutdown()

    (await scenario())


async def test_operator_interruption_pauses_harness_goal(tmp_path):
    class BlockingConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            self.prompts.append(prompt)
            yield HarnessEvent(type="started", external_session_id="vendor-blocked")
            await asyncio.Event().wait()

    async def scenario() -> None:
        store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

        async def open_blocked(request):
            connection = BlockingConnection(request)
            adapter.connections.append(connection)
            return connection

        adapter.open = open_blocked
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(
            created.session.id, "Start interruptible work"
        )
        for _ in range(300):
            if adapter.connections:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("harness connection did not start")
        turn = (await store.list_session_entities(ChatTurn, created.session.id))[0]
        await runtime.cancel_turn(turn.harness_turn_id, reason="Operator stop")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        assert (await store.get(HarnessTurn, turn.harness_turn_id)).status in {
            HarnessTurnStatus.CANCELLED,
            HarnessTurnStatus.INTERRUPTED,
        }
        assert (
            len((await store.list_session_entities(ChatTurn, created.session.id))) == 1
        )
        await runtime.shutdown()

    (await scenario())


@pytest.mark.parametrize("cancel_parent", [False, True])
async def test_cancelling_a_goal_stops_its_running_vendor_response(
    tmp_path, cancel_parent
):
    interrupted = asyncio.Event()

    class BlockingConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            self.prompts.append(prompt)
            yield HarnessEvent(type="started", external_session_id="vendor-blocked")
            await asyncio.Event().wait()

        async def interrupt(self) -> None:
            interrupted.set()

    store, _engagement, _profile, _mcp, adapter, runtime = await _runtime(tmp_path)

    async def open_blocked(request):
        connection = BlockingConnection(request)
        adapter.connections.append(connection)
        return connection

    adapter.open = open_blocked
    goals = ChatGoalService(store, runtime)
    family = [await _new_goal(goals) for _ in range(2)]
    parent, child = family
    await store.update(ChatGoal, child.goal.id, {"parent_goal_id": parent.goal.id})
    for created in family:
        current = await goals.get(created.session.id)
        await goals.write(
            created.session.id,
            GoalWrite(expected_revision=current.revision, action="start"),
        )
    await runtime.dispatch_running_goal(child.session.id, "Start long work")
    async with asyncio.timeout(10):
        while not (adapter.connections and adapter.connections[0].prompts):
            await asyncio.sleep(0.01)
    turn = (await store.list_session_entities(ChatTurn, child.session.id))[0]

    session_id = (parent if cancel_parent else child).session.id
    current = await goals.get(session_id)
    await goals.write(
        session_id, GoalWrite(expected_revision=current.revision, action="cancel")
    )

    assert (await store.get(HarnessTurn, turn.harness_turn_id)).status == (
        HarnessTurnStatus.CANCELLED
    )
    assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.CANCELLED
    await asyncio.wait_for(interrupted.wait(), 10)
    await asyncio.sleep(0.05)
    stopped = await goals.get(child.session.id)
    assert stopped.status == ChatGoalStatus.CANCELLED
    assert stopped.execution_claim_id is None
    assert len(await store.list_session_entities(ChatTurn, child.session.id)) == 1
    await runtime.shutdown()


@pytest.mark.parametrize(
    ("initial_kind", "next_kind"),
    [
        (HarnessKind.CODEX_APP_SERVER, HarnessKind.GROK_ACP),
        (HarnessKind.GROK_ACP, HarnessKind.CODEX_APP_SERVER),
    ],
)
async def test_goal_resume_uses_saved_next_harness_in_same_chat(
    tmp_path, initial_kind, next_kind
):
    async def scenario() -> None:
        store, _engagement, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
        if profile.kind != initial_kind:
            profile = await store.update(
                HarnessProfile,
                profile.id,
                {"kind": initial_kind},
                expected_revision=profile.revision,
            )
        next_profile = await store.create(
            HarnessProfile(
                id="harness-next",
                name="Next harness fixture",
                kind=next_kind,
                executable="/bin/true",
                default_model="next-model",
                capabilities=profile.capabilities.model_copy(
                    update={"models": ["next-model"]}
                ),
                privacy=profile.privacy,
            )
        )
        # Core's chat service owns runtime switches for its store.
        chat_service = ChatService(store, workspace_resolver=lambda _: tmp_path)
        chat_service.runtime_switcher.harness_runtime = runtime
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=1)
        session_id = created.session.id
        old_harness_id = created.session.harness_session_id
        started = await goals.write(
            session_id,
            GoalWrite(expected_revision=created.goal.revision, action="start"),
        )
        blocked = await goals.write(
            session_id,
            GoalWrite(
                expected_revision=started.revision,
                action="block",
                reason="Switch to an available harness",
            ),
        )
        chat = await store.get(ChatSession, session_id)
        saved = await update_chat_assistant_config(
            store,
            chat,
            ChatAssistantConfigPatch(
                backend=ChatBackend.HARNESS,
                profile_id=next_profile.id,
                model="next-model",
            ),
            expected_revision=chat.revision,
        )
        # Since #939 a blocked goal leaves the chat idle, so the selected
        # harness is bound to the same chat at once rather than at resume.
        assert saved.id == session_id
        assert saved.harness_session_id != old_harness_id
        assert saved.harness_profile_id == next_profile.id

        (
            await goals.write(
                session_id,
                GoalWrite(expected_revision=blocked.revision, action="resume"),
            )
        )
        turn_id = await runtime.dispatch_running_goal(session_id, "Resume this goal")
        assert turn_id
        await _wait_for_goal(goals, session_id, ChatGoalStatus.PAUSED)
        chat = await store.get(ChatSession, session_id)
        turn = await store.get(ChatTurn, turn_id)
        harness_session = await store.get(HarnessSession, chat.harness_session_id)
        assert chat.id == session_id
        assert chat.harness_session_id != old_harness_id
        assert chat.harness_profile_id == next_profile.id
        assert chat.model == "next-model"
        assert harness_session.harness_profile_id == next_profile.id
        assert turn.goal_id == created.goal.id
        assert turn.harness_turn_id
        assert adapter.connections[0].request.profile.id == next_profile.id
        await runtime.shutdown()

    (await scenario())


async def test_goal_survives_harness_session_rollover_with_one_transcript(tmp_path):
    async def scenario() -> None:
        store, engagement, profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals, step_budget=1)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        await runtime.dispatch_running_goal(created.session.id, "First model")
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        first_session = (
            await store.get(ChatSession, created.session.id)
        ).harness_session_id
        paused = await goals.get(created.session.id)
        expanded = await goals.update(
            created.session.id,
            GoalUpdate(
                expected_revision=paused.revision,
                objective=paused.objective,
                completion_criteria=paused.completion_criteria,
                plan=paused.plan,
                step_budget=2,
            ),
        )
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=expanded.revision, action="resume"),
            )
        )
        _chat, second, harness_turn = await runtime.prepare_chat(
            engagement_id=engagement.id,
            profile_id=profile.id,
            model="alternate-model",
            prompt="Continue after model change",
            chat_session_id=created.session.id,
            goal_id=created.goal.id,
            harness_session_id=None,
            mcp_server_ids=None,
            include_knowledge=False,
        )
        (await runtime.start_chat_turn(harness_turn.id))
        await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)
        latest_session = await store.get(ChatSession, created.session.id)
        assert latest_session.harness_session_id != first_session
        assert latest_session.model == "alternate-model"
        assert second.goal_id == created.goal.id
        assert [
            turn.goal_id
            for turn in (
                await store.list_session_entities(ChatTurn, created.session.id)
            )
        ] == [created.goal.id, created.goal.id]
        assert (
            len((await store.list_session_entities(ChatMessage, created.session.id)))
            == 4
        )
        await runtime.shutdown()

    (await scenario())


async def test_restart_interrupts_queued_turn_and_continues_goal(tmp_path):
    async def scenario() -> None:
        store, engagement, profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await _new_goal(goals)
        (
            await goals.write(
                created.session.id,
                GoalWrite(expected_revision=created.goal.revision, action="start"),
            )
        )
        _chat, turn, harness_turn = await runtime.prepare_chat(
            engagement_id=engagement.id,
            profile_id=profile.id,
            model="test-model",
            prompt="Accepted before restart",
            chat_session_id=created.session.id,
            goal_id=created.goal.id,
            harness_session_id=None,
            mcp_server_ids=None,
            include_knowledge=False,
        )
        assert (await goals.get(created.session.id)).execution_claim_id == turn.id
        await runtime.startup()
        assert (
            await store.get(HarnessTurn, harness_turn.id)
        ).status == HarnessTurnStatus.INTERRUPTED
        assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.INTERRUPTED
        goal = await goals.get(created.session.id)
        # Core continues the goal itself: it stays running with its one
        # automatic retry armed against the interrupted turn.
        assert goal.status == ChatGoalStatus.RUNNING
        assert goal.execution_claim_id is None
        retry = goal.metadata["provider_auto_retry"]
        assert retry["failed_turn_id"] == turn.id
        assert "restarted" in retry["error"]
        await runtime.shutdown()

    (await scenario())


async def test_harness_goal_time_limit_is_enforced_before_dispatch(tmp_path):
    async def scenario() -> None:
        store, _engagement, _profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
        goals = ChatGoalService(store, runtime)
        created = await goals.create_conversation(
            GoalConversationCreate(
                engagement_id="eng-a",
                backend=ChatBackend.HARNESS,
                harness_profile_id="harness-a",
                model="test-model",
                tools_enabled=False,
                objective="Bounded work",
                completion_criteria=["Evidence retained"],
                time_budget_seconds=1800,
            )
        )
        running = await goals.write(
            created.session.id,
            GoalWrite(expected_revision=created.goal.revision, action="start"),
        )
        (
            await store.update(
                type(running),
                running.id,
                {"active_since": utc_now() - timedelta(seconds=1801)},
                expected_revision=running.revision,
            )
        )
        assert (
            await runtime.dispatch_running_goal(created.session.id, "Too late") is None
        )
        assert (
            await goals.get(created.session.id)
        ).blocked_reason == "Goal active-time budget is exhausted."
        assert (await store.list_session_entities(ChatTurn, created.session.id)) == []
        await runtime.shutdown()

    (await scenario())


async def _follow_up_queued_behind_a_finished_turn(tmp_path):
    """Queue a follow-up while a harness turn runs, then let that turn finish."""
    store, _engagement, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class WaitingConnection(FakeConnection):
        async def run_turn(
            self, prompt: str, *, model: str, images=None
        ) -> AsyncIterator[HarnessEvent]:
            async for event in super().run_turn(prompt, model=model, images=images):
                yield event
                if event.type == "started" and len(self.prompts) == 1:
                    first_started.set()
                    await release_first.wait()

    async def open_waiting(request):
        connection = WaitingConnection(request)
        adapter.connections.append(connection)
        return connection

    adapter.open = open_waiting
    _session, _chat_turn, harness_turn = await runtime.prepare_chat(
        engagement_id="eng-a",
        profile_id=profile.id,
        model="test-model",
        prompt="First work",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=None,
        include_knowledge=False,
    )
    (await runtime.start_chat_turn(harness_turn.id))
    first = runtime._chat_turn_tasks[harness_turn.id]
    await asyncio.wait_for(first_started.wait(), timeout=5)
    session_id = harness_turn.chat_session_id
    queue_service = ChatQueueService(store, None, runtime)
    queued = await queue_service.write(
        session_id,
        QueueWrite(
            action="enqueue",
            expected_revision=0,
            idempotency_key="while-first-turn-runs",
            request=ChatCompletionRequest(
                backend="harness",
                harness_profile_id=profile.id,
                engagement_id="eng-a",
                session_id=session_id,
                model="test-model",
                messages=[{"role": "user", "content": "Queued operator follow-up"}],
                include_knowledge=False,
            ),
        ),
    )
    release_first.set()
    await asyncio.wait_for(first, 10)
    # The finished turn recorded its run on the profile.
    assert (await store.get(HarnessProfile, profile.id)).revision > queued.items[0][
        "profile_revision"
    ]
    return store, profile, adapter, runtime, queue_service, session_id


async def _settle_queue(queue_service, session_id):
    for _ in range(300):
        queue = await queue_service.get(session_id)
        if queue.paused or all(
            item["status"] in {"complete", "cancelled", "needs_review"}
            for item in queue.items
        ):
            return queue
        await queue_service.step(queue)
        await asyncio.sleep(0.02)
    pytest.fail("queued follow-up did not settle")


async def test_a_turns_own_profile_bookkeeping_does_not_park_a_queued_follow_up(
    tmp_path,
):
    async def scenario() -> None:
        (
            store,
            profile,
            adapter,
            runtime,
            queue_service,
            session_id,
        ) = await _follow_up_queued_behind_a_finished_turn(tmp_path)
        queue = await _settle_queue(queue_service, session_id)
        assert not queue.paused
        assert queue.items[0]["status"] == "complete"
        assert "Queued operator follow-up" in adapter.connections[0].prompts[-1]
        await runtime.shutdown()

    (await scenario())


@pytest.mark.parametrize(
    "change",
    [
        {"permission_mode": "unrestricted"},
        {"default_model": "other-model"},
        {"privacy": {"local_only": True, "permits_sensitive_data": False}},
    ],
)
async def test_a_security_relevant_profile_change_still_parks_a_follow_up(
    tmp_path, change
):
    async def scenario() -> None:
        (
            store,
            profile,
            adapter,
            runtime,
            queue_service,
            session_id,
        ) = await _follow_up_queued_behind_a_finished_turn(tmp_path)
        current = await store.get(HarnessProfile, profile.id)
        (
            await store.update(
                HarnessProfile, profile.id, change, expected_revision=current.revision
            )
        )
        queue = await _settle_queue(queue_service, session_id)
        assert queue.paused
        assert queue.items[0]["status"] == "needs_review"
        assert all(
            "Queued operator follow-up" not in prompt
            for prompt in adapter.connections[0].prompts
        )
        await runtime.shutdown()

    (await scenario())


pytestmark = pytest.mark.anyio


async def test_dispatch_starts_the_turn_when_a_note_retires_on_the_way(tmp_path):
    """Starting the turn retires a superseded note, which saves the goal.

    The turn save then compared against the goal read before that save and
    refused it as changed; the dispatcher swallowed the conflict, so a
    resume answered success and started no turn.
    """

    from nebula.v3.chat_goals import GoalNoteCreate

    store, _engagement, _profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
    goals = ChatGoalService(store, runtime)
    created = await _new_goal(goals, step_budget=None)
    session_id = created.session.id
    await goals.add_note(
        session_id,
        GoalNoteCreate(
            text="Hold the first approach.",
            author="butler",
            release_condition={"kind": "until_note_superseded"},
        ),
    )
    await goals.add_note(
        session_id, GoalNoteCreate(text="Try the second approach.", author="butler")
    )
    goal = await goals.get(session_id)
    await goals.write(
        session_id, GoalWrite(expected_revision=goal.revision, action="start")
    )
    turn_id = await runtime.dispatch_running_goal(session_id, "Resume this goal")
    assert turn_id is not None
    assert any(
        turn.id == turn_id
        for turn in await store.list_session_entities(ChatTurn, session_id)
    )
    # The turn records the one-off note it was given.
    [note] = (await goals.get(session_id)).supervisor_notes
    assert note.text == "Try the second approach."
    assert note.delivered_turn_id == turn_id


async def test_new_harness_goal_keeps_its_selected_mcp_servers_on_the_first_turn(
    tmp_path,
):
    store, _engagement, _profile, mcp, _adapter, runtime = await _runtime(tmp_path)
    goals = ChatGoalService(store, runtime)
    created = await goals.create_conversation(
        GoalConversationCreate(
            engagement_id="eng-a",
            backend=ChatBackend.HARNESS,
            harness_profile_id="harness-a",
            model="test-model",
            mcp_server_ids=[mcp.id],
            objective="Investigate with the selected server",
            completion_criteria=["The result has evidence"],
            step_budget=1,
        )
    )
    await goals.write(
        created.session.id,
        GoalWrite(expected_revision=created.goal.revision, action="start"),
    )
    assert await runtime.dispatch_running_goal(created.session.id, "Begin")
    await _wait_for_goal(goals, created.session.id, ChatGoalStatus.PAUSED)

    chat = await store.get(ChatSession, created.session.id)
    # The first turn used the session the goal was created with.
    assert chat.harness_session_id == created.session.harness_session_id
    session = await store.get(HarnessSession, chat.harness_session_id)
    assert session.mcp_server_ids == [mcp.id]
    [turn] = await store.list_session_entities(ChatTurn, chat.id)
    assert turn.request_snapshot["mcp_server_ids"] == [mcp.id]
    await runtime.shutdown()
