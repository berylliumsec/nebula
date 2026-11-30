"""Parallel Butler checks join one fix instead of each opening their own."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from nebula.v3.butler_recovery import ButlerRecoveryAgent
from nebula.v3.chat_goals import ChatGoalService, GoalConversationCreate
from nebula.v3.database import Database
from nebula.v3.domain import (
    ButlerRecoveryCase,
    ChatGoal,
    ChatSession,
    Engagement,
    ProviderProfile,
    ScopePolicy,
)
from nebula.v3.storage import NebulaStore, StoreTransaction
from nebula.v3.tools import ToolInvocation
from nebula.v3.work import WorkCreate, WorkService, work_components


async def test_work_create_dedupe_key_returns_the_item_another_chat_created(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    project = await store.create(Engagement(name="Release"))
    service = WorkService(store)
    components = work_components(
        service,
        project.id,
        tmp_path,
        ScopePolicy(id=f"scope:{project.id}", engagement_id=project.id),
    )
    chats = [
        await store.create(
            ChatSession(
                engagement_id=project.id,
                title=f"Butler check {index}",
                model="test-model",
                provider_profile_id="provider-1",
            )
        )
        for index in range(2)
    ]

    async def create(chat: ChatSession, request_id: str) -> dict:
        return (
            await components.broker.execute(
                ToolInvocation(
                    engagement_id=project.id,
                    run_id=f"turn-{chat.id}",
                    chat_session_id=chat.id,
                    tool_name="work_create",
                    arguments={
                        "title": "Fix the shared importer defect",
                        "request_id": request_id,
                        "dedupe_key": "importer-shared-defect",
                    },
                    workspace=tmp_path,
                ),
                components.scope,
            )
        ).output

    first = await create(chats[0], "check-a")
    second = await create(chats[1], "check-b")
    assert "existing" not in first
    assert second["existing"] is True
    assert second["item"]["id"] == first["item"]["id"]
    other = await service.create(
        project.id,
        WorkCreate(title="Unrelated", dedupe_key="cache-key-defect"),
        actor_id="operator",
    )
    assert other.id != first["item"]["id"]


@pytest.fixture(params=["sqlite", "postgresql"])
def store_url(request, tmp_path):
    if request.param == "sqlite":
        yield str(tmp_path / "core.db")
        return
    configured = os.getenv("NEBULA_TEST_POSTGRES_URL")
    if not configured:
        pytest.skip("NEBULA_TEST_POSTGRES_URL is required for the PostgreSQL case")
    url = make_url(Database._normalize_sync_url(configured))
    schema = "nebula_dedupe_" + uuid4().hex[:12]
    engine = create_engine(url, pool_size=1, max_overflow=0, pool_timeout=10)
    with engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    scoped = url.update_query_dict({"options": f"-csearch_path={schema}"})
    try:
        yield scoped.render_as_string(hide_password=False)
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        engine.dispose()


async def test_goal_conversation_dedupe_key_returns_the_open_goal(
    store_url, monkeypatch
):
    store = NebulaStore(store_url)
    project = await store.create(Engagement(name="Release"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    service = ChatGoalService(store)
    # A second Core process: its own connections, racing on the same key.
    other_service = ChatGoalService(NebulaStore(store_url))
    add_all = StoreTransaction.add_all

    async def slow_add_all(self, entities):
        # Hold the gap between the lookup and the insert open.
        await asyncio.sleep(0.3)
        return await add_all(self, entities)

    monkeypatch.setattr(StoreTransaction, "add_all", slow_add_all)

    def body(dedupe_key: str = "importer-shared-defect") -> GoalConversationCreate:
        return GoalConversationCreate(
            engagement_id=project.id,
            provider_id=provider.id,
            model="model-a",
            objective="Repair the shared importer defect",
            completion_criteria=["Merged"],
            butler_initiated=True,
            dedupe_key=dedupe_key,
        )

    # Two checks racing on one defect get one goal.
    first, second = await asyncio.gather(
        service.create_conversation(body()), other_service.create_conversation(body())
    )
    assert first.goal.id == second.goal.id
    assert sorted([first.already_exists, second.already_exists]) == [False, True]
    assert first.goal.metadata["dedupe_key"] == "importer-shared-defect"
    goals = await store.find_entities(ChatGoal, {}, engagement_id=project.id)
    assert len(goals) == 1
    # Another key is other work.
    other = await service.create_conversation(body(dedupe_key="cache-key-defect"))
    assert other.goal.id != first.goal.id and not other.already_exists
    # Once the goal is closed, the key can start a new one.
    (await store.update(ChatGoal, first.goal.id, {"status": "cancelled"}))
    again = await service.create_conversation(body())
    assert not again.already_exists and again.goal.id != first.goal.id


async def test_event_check_sees_other_checks_butler_goals_and_open_work(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    project = await store.create(Engagement(name="Release"))
    work = WorkService(store)

    def case(index: int, status: str) -> ButlerRecoveryCase:
        return ButlerRecoveryCase(
            engagement_id=project.id,
            trigger="immediate",
            signal="goal.blocked",
            source_event_id=f"event-{index}",
            source_event_sequence=index,
            authority_revision=1,
            status=status,
            summary=f"Goal blocked {index}",
        )

    this = await store.create(case(1, "investigating"))
    sibling = await store.create(case(2, "investigating"))
    (await store.create(case(3, "resolved")))
    butler_chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Importer fix",
            model="test-model",
            provider_profile_id="provider-1",
            metadata={"butler_initiated": True},
        )
    )
    feature_chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Feature goal",
            model="test-model",
            provider_profile_id="provider-1",
        )
    )
    fix = await store.create(
        ChatGoal(
            engagement_id=project.id,
            session_id=butler_chat.id,
            objective="Fix it",
            completion_criteria=["Merged"],
            status="running",
            metadata={"dedupe_key": "importer-defect"},
        )
    )
    (
        await store.create(
            ChatGoal(
                engagement_id=project.id,
                session_id=feature_chat.id,
                objective="Build feature",
                completion_criteria=["Done"],
                status="blocked",
                blocked_reason="Waiting on the importer fix",
            )
        )
    )
    item = await work.create(
        project.id, WorkCreate(title="Importer fix", status="in_progress"), actor_id="b"
    )
    done = await work.create(
        project.id, WorkCreate(title="Old fix", status="done"), actor_id="b"
    )
    agent = ButlerRecoveryAgent(
        store,
        provider_factory=lambda _: None,
        harness_runtime=None,
        artifact_store=None,
        work=None,
        memory=None,
    )
    in_flight = await agent._in_flight(this)
    assert [check["case_id"] for check in in_flight["other_butler_checks"]] == [
        sibling.id
    ]
    assert [goal["goal_id"] for goal in in_flight["open_butler_goals"]] == [fix.id]
    assert in_flight["open_butler_goals"][0]["dedupe_key"] == "importer-defect"
    item_ids = [entry["item_id"] for entry in in_flight["recent_open_work_items"]]
    assert item.id in item_ids and done.id not in item_ids
