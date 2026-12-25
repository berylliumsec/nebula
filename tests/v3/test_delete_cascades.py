"""What deleting a chat, a mission or a project takes with it, and what it keeps.

Each delete runs in a project execution worker on SQLite and PostgreSQL.
"""

import pytest
from sqlalchemy import func, select

from nebula.v3.browser_research import BrowserResearchService
from nebula.v3.browser_security import BrowserSecurityService
from nebula.v3.database import (
    LinkedMemoryCardRow,
    LinkedMemoryCardSourceRow,
    LinkedMemoryCursorRow,
    LinkedMemoryGoalRunRow,
    LinkedMemoryLinkRow,
    LinkedMemorySettingsRow,
)
from nebula.v3.domain import (
    AgentRun,
    BrowserRepeaterResult,
    BrowserRepeaterTab,
    ChatGoalUsageCharge,
    ChatGoal,
    ChatPlanDirective,
    ChatSession,
    ChatSubagent,
    ChatTaskPlan,
    ChatTokenUsage,
    ChatTurn,
    Engagement,
    HarnessSession,
    HarnessTurn,
    utc_now,
)
from nebula.v3.execution_scope import execution_context
from nebula.v3.linked_memory import LinkedMemoryStore, LinkedMemoryWrite
from nebula.v3.storage import ConflictError, NotFoundError
from tests.v3.test_execution_scope import (
    anyio_backend as anyio_backend,
    execution as execution,
)
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

LINKED_MEMORY_TABLES = (
    LinkedMemorySettingsRow,
    LinkedMemoryCursorRow,
    LinkedMemoryGoalRunRow,
    LinkedMemoryCardRow,
    LinkedMemoryCardSourceRow,
    LinkedMemoryLinkRow,
)


async def _chat(store, chat_id, **fields):
    return await store.create(
        ChatSession(
            id=chat_id,
            engagement_id="mine",
            title=chat_id,
            model="inert",
            provider_profile_id="provider",
            **fields,
        )
    )


async def _subagent(store, parent, child, status="completed"):
    return await store.create(
        ChatSubagent(
            id=f"{parent}-{child}",
            engagement_id="mine",
            parent_session_id=parent,
            parent_turn_id=f"turn-of-{parent}",
            child_session_id=child,
            name=child,
            task="Inert fixture",
            status=status,
            finished_at=None if status == "running" else utc_now(),
        )
    )


async def _card(memory, run, key, session_id, links=()):
    run, _ = await memory.commit_chunk(
        run,
        cards=[
            {
                "key": key,
                "kind": "fact",
                "title": key,
                "summary": f"Summary of {key}",
                "authority": "operator_statement",
                "source": {
                    "kind": "chat_message",
                    "ref": {"session_id": session_id},
                    "excerpt": f"{key} quoted in {session_id}",
                },
            }
        ],
        links=[
            {
                "from": key,
                "to": target,
                "type": "related",
                "state": "accepted",
                "reason": "Inert fixture",
                "basis": "text",
            }
            for target in links
        ],
        position={"session": 0, "after": 0},
        usage={},
        model="inert",
    )
    return run


async def _linked_memory_counts(store, project_id):
    async with store.database.session() as session:
        return [
            await session.scalar(
                select(func.count())
                .select_from(table)
                .where(table.engagement_id == project_id)
            )
            for table in LINKED_MEMORY_TABLES
        ]


async def test_chat_delete_takes_every_level_of_subagents(execution):
    control, runtime, _, lease = execution
    for name in ("root", "child", "grandchild", "unrelated"):
        await _chat(control, name)
    await _subagent(control, "root", "child")
    nested = await _subagent(control, "child", "grandchild", "running")

    with execution_context(lease):
        with pytest.raises(ConflictError, match="subagent is running"):
            await runtime.delete_chat_session("root")
        await runtime.update(
            ChatSubagent, nested.id, {"status": "completed", "finished_at": utc_now()}
        )
        await runtime.delete_chat_session("root")

    left = await control.list_entities(ChatSession, engagement_id="mine")
    assert [chat.id for chat in left] == ["unrelated"]
    assert await control.list_entities(ChatSubagent, engagement_id="mine") == []


async def test_chat_delete_takes_plans_and_charges_but_not_a_surviving_goals(
    execution,
):
    control, runtime, _, lease = execution
    for name in ("parent", "gone"):
        await _chat(control, name)
        await control.create(
            ChatGoal(
                id=f"goal-{name}",
                engagement_id="mine",
                session_id=name,
                objective="Inert fixture",
                completion_criteria=["Inert fixture"],
            )
        )
        await control.create(
            ChatGoalUsageCharge(
                id=f"charge-{name}",
                engagement_id="mine",
                goal_id=f"goal-{name}",
                subagent_id="any",
                child_turn_id="turn-in-gone",
                usage=ChatTokenUsage(),
            )
        )
        await control.create(
            ChatTaskPlan(
                id=f"plan-{name}",
                engagement_id="mine",
                session_id=name,
                turn_id=f"turn-in-{name}",
            )
        )
        await control.create(
            ChatPlanDirective(
                id=f"directive-{name}",
                engagement_id="mine",
                session_id=name,
                target_kind="agent",
                target_id=name,
                reason="Inert fixture",
            )
        )

    with execution_context(lease):
        await runtime.delete_chat_session("gone")

    for model, prefix in (
        (ChatGoalUsageCharge, "charge"),
        (ChatTaskPlan, "plan"),
        (ChatPlanDirective, "directive"),
    ):
        left = await control.list_entities(model, engagement_id="mine")
        assert [item.id for item in left] == [f"{prefix}-parent"]


async def test_harness_session_goes_with_the_last_chat_or_mission_using_it(execution):
    control, runtime, _, lease = execution
    for name in ("own", "earlier", "shared"):
        await control.create(
            HarnessSession(
                id=name, engagement_id="mine", harness_profile_id="h", model="inert"
            )
        )
    for run_id, session_id in (("run-own", "own"), ("run-shared", "shared")):
        await control.create(
            AgentRun(
                id=run_id,
                engagement_id="mine",
                objective="Inert fixture",
                backend="harness",
                status="complete",
                harness_profile_id="h",
                harness_session_id=session_id,
            )
        )
    # The mission moved to another vendor session after its first turn.
    await control.create(
        HarnessTurn(
            engagement_id="mine",
            harness_session_id="earlier",
            origin="mission",
            run_id="run-own",
            prompt="Inert fixture",
            status="complete",
        )
    )
    await control.create(
        ChatSession(
            id="harness-chat",
            engagement_id="mine",
            title="Shared",
            model="inert",
            backend="harness",
            harness_profile_id="h",
            harness_session_id="shared",
        )
    )

    async def left():
        rows = await control.list_entities(HarnessSession, engagement_id="mine")
        return sorted(row.id for row in rows)

    with execution_context(lease):
        assert await runtime.validate_run_delete("run-own") == ["earlier", "own"]
        await runtime.delete_run("run-own")
        assert await left() == ["shared"]
        assert await runtime.validate_chat_session_delete("harness-chat") == []
        await runtime.delete_chat_session("harness-chat")
        assert await left() == ["shared"]
        await runtime.delete_run("run-shared")
        assert await left() == []


async def test_chat_delete_removes_only_the_linked_memory_it_alone_supports(execution):
    control, runtime, _, lease = execution
    await _chat(control, "gone")
    await _chat(control, "kept")
    await control.create(
        ChatGoal(
            id="goal-gone",
            engagement_id="mine",
            session_id="gone",
            objective="Inert fixture",
            completion_criteria=["Inert fixture"],
        )
    )
    memory = LinkedMemoryStore(runtime)
    with execution_context(lease):
        run = await memory.create_run("mine", "goal-gone", ["gone"])
        await _card(memory, run, "only-gone", "gone")
        [gone_card] = await memory.cards("mine")
        run = await memory.create_run("mine", "goal-kept", ["kept"])
        run = await _card(memory, run, "both", "gone", [gone_card["id"]])
        await _card(memory, run, "both", "kept")

        await runtime.delete_chat_session("gone")

        [card] = await memory.cards("mine")
        assert card["title"] == "both"
        assert [source["excerpt"] for source in card["sources"]] == [
            "both quoted in kept"
        ]
        assert card["links"] == []
        assert await memory.run("goal-gone") is None
        assert await memory.run("goal-kept") is not None


@pytest.mark.parametrize("archived", [True, False])
async def test_project_delete_removes_its_linked_memory(execution, archived):
    control, runtime, _, lease = execution
    memory = LinkedMemoryStore(control)
    for project_id in ("mine", "other"):
        await memory.write_settings(
            project_id,
            LinkedMemoryWrite(stage="shadow", expected_revision=0),
            actor="o",
        )
        run = await memory.create_run(project_id, f"goal-{project_id}", ["chat"])
        run = await _card(memory, run, "first", "chat")
        [first] = await memory.cards(project_id)
        await _card(memory, run, "second", "chat", [first["id"]])
    assert await _linked_memory_counts(control, "mine") == [1, 1, 1, 2, 2, 1]

    if archived:
        project = await control.update(Engagement, "mine", {"status": "archived"})
        # The fixture's turn is still active and would refuse the delete.
        await control.delete(ChatTurn, "turn-mine")
        with execution_context(lease):
            await runtime.delete_archived_engagement(
                "mine", expected_revision=project.revision
            )
    else:
        await control.delete(Engagement, "mine")

    with pytest.raises(NotFoundError):
        await control.get(Engagement, "mine")
    assert await _linked_memory_counts(control, "mine") == [0] * 6
    assert await _linked_memory_counts(control, "other") == [1, 1, 1, 2, 2, 1]


async def test_repeater_tab_and_results_are_deleted_together_or_not_at_all(execution):
    control, runtime, _, lease = execution
    for tab_id in ("tab", "other-tab"):
        await control.create(
            BrowserRepeaterTab(
                id=tab_id,
                engagement_id="mine",
                session_id="browser",
                identity_id="identity",
                name="Inert fixture",
                method="GET",
                url="https://app.example.test/",
            )
        )
        for sequence in range(2):
            await control.create(
                BrowserRepeaterResult(
                    engagement_id="mine", tab_id=tab_id, sequence=sequence
                )
            )
    service = BrowserResearchService(runtime, BrowserSecurityService(runtime))

    async def results(tab_id):
        return len(
            await control.find_entities(
                BrowserRepeaterResult, {"tab_id": tab_id}, engagement_id="mine"
            )
        )

    with execution_context(lease):
        with pytest.raises(ConflictError):
            await service.delete_repeater_tab("tab", 6)
        assert await results("tab") == 2
        await service.delete_repeater_tab("tab", 1)

    with pytest.raises(NotFoundError):
        await control.get(BrowserRepeaterTab, "tab")
    assert (await results("tab"), await results("other-tab")) == (0, 2)
