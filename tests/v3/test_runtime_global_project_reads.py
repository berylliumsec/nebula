"""Ownerless child projects retain their durable Work and chat read views."""

import pytest
from sqlalchemy import func, select

from nebula.v3.database import ProjectOwnershipRow, RuntimeCommandRow
from nebula.v3.domain import (
    Approval,
    ChatMessage,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    RiskClass,
    ToolCallOrigin,
    WorkItem,
    WorkUpdate,
)
from tests.v3.test_runtime_global_reads import AUTH

pytest_plugins = (
    "tests.v3.test_runtime_coordination",
    "tests.v3.test_runtime_global_reads",
)

pytestmark = pytest.mark.anyio


def anyio_backend():
    return "asyncio"


@pytest.fixture
async def project_reads(reads):
    return reads


async def test_workbench_chat_read_checks_project_and_returns_bounded_history(
    project_reads,
):
    store = project_reads.store
    project = await store.create(Engagement(name="Workbench"))
    other = await store.create(Engagement(name="Other"))
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Saved chat",
            provider_profile_id="provider",
            model="model",
        )
    )
    await store.create_many(
        [
            ChatMessage(
                engagement_id=project.id,
                session_id=chat.id,
                sequence=sequence,
                role="assistant",
                content=f"Saved message {sequence}",
                reasoning="Deferred reasoning",
            )
            for sequence in range(1, 63)
        ]
    )
    side = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Side chat",
            parent_session_id=chat.id,
            provider_profile_id="provider",
            model="model",
            metadata={"side_chat": True},
        )
    )
    await store.create(
        ChatMessage(
            engagement_id=project.id,
            session_id=side.id,
            sequence=1,
            role="assistant",
            content="Side chat message",
        )
    )

    client = project_reads.client
    path = f"/api/v1/engagements/{project.id}/chat-sessions/{chat.id}/workbench"
    assert (await client.get(path)).status_code == 401
    wrong_project = await client.get(
        f"/api/v1/engagements/{other.id}/chat-sessions/{chat.id}/workbench",
        headers=AUTH,
    )
    assert wrong_project.status_code == 404
    assert wrong_project.json() == {
        "detail": "Conversation is not in this project",
        "code": "workbench_chat_not_found",
    }

    response = await client.get(path, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    entry = response.json()
    summary = await client.get(f"/api/v1/chat-sessions/{chat.id}", headers=AUTH)
    assert entry["session"] == summary.json()
    assert [item["sequence"] for item in entry["messages"]] == list(range(2, 63))
    assert all(
        not item["reasoning"] and item["metadata"]["reasoning_available"]
        for item in entry["messages"]
    )

    legacy = await client.get(
        f"/api/v1/engagements/{project.id}/chat-sessions/{side.id}/workbench",
        headers=AUTH,
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["session"]["parent_session_id"] == chat.id
    assert legacy.json()["messages"] == []


async def test_ownerless_child_work_and_chat_reads_stay_project_scoped(project_reads):
    parent = await project_reads.store.create(Engagement(name="Parent"))
    child = await project_reads.store.create(
        Engagement(name="Child", parent_engagement_id=parent.id)
    )
    other = await project_reads.store.create(Engagement(name="Other"))

    child_item = await project_reads.store.create(
        WorkItem(engagement_id=child.id, title="Child work")
    )
    await project_reads.store.create(
        WorkItem(engagement_id=other.id, title="Other work")
    )
    update = await project_reads.store.create(
        WorkUpdate(
            engagement_id=child.id,
            item_id=child_item.id,
            summary="Child update",
            status="in_progress",
            actor_kind="operator",
            actor_id="operator",
        )
    )
    chat = await project_reads.store.create(
        ChatSession(
            engagement_id=child.id,
            title="Child chat",
            provider_profile_id="provider",
            model="model",
        )
    )
    await project_reads.store.create(
        ChatTurn(
            engagement_id=child.id,
            session_id=chat.id,
            provider_profile_id="provider",
            model="model",
            status=ChatTurnStatus.INTERRUPTED,
        )
    )
    await project_reads.store.create(
        ChatMessage(
            engagement_id=child.id,
            session_id=chat.id,
            sequence=1,
            role="user",
            content="A child-only searchable phrase",
        )
    )

    work = await project_reads.client.get(
        f"/api/v1/engagements/{child.id}/work", headers=AUTH
    )
    assert work.status_code == 200, work.text
    assert [item["id"] for item in work.json()] == [child_item.id]

    updates = await project_reads.client.get(
        f"/api/v1/engagements/{child.id}/work/{child_item.id}/updates",
        headers=AUTH,
    )
    assert updates.status_code == 200, updates.text
    assert [item["id"] for item in updates.json()] == [update.id]

    sessions = await project_reads.client.get(
        "/api/v1/chat-sessions", params={"engagement_id": child.id}, headers=AUTH
    )
    assert sessions.status_code == 200, sessions.text
    assert [item["id"] for item in sessions.json()] == [chat.id]

    activity = await project_reads.client.get(
        "/api/v1/chat/session-activity",
        params={"engagement_id": child.id},
        headers=AUTH,
    )
    assert activity.status_code == 200, activity.text
    assert activity.json() == [
        {"session_id": chat.id, "state": "idle", "turn_id": None}
    ]
    assert activity.headers["etag"]
    unchanged = await project_reads.client.get(
        "/api/v1/chat/session-activity",
        params={"engagement_id": child.id},
        headers={**AUTH, "If-None-Match": activity.headers["etag"]},
    )
    assert unchanged.status_code == 304

    for _ in range(2):
        await project_reads.store.create(
            ChatTurn(
                engagement_id=child.id,
                session_id=chat.id,
                provider_profile_id="provider",
                model="model",
                status=ChatTurnStatus.QUEUED,
            )
        )
    duplicate_turns = await project_reads.client.get(
        "/api/v1/chat/session-activity",
        params={"engagement_id": child.id},
        headers=AUTH,
    )
    assert duplicate_turns.status_code == 409

    search = await project_reads.client.get(
        f"/api/v1/chat/projects/{child.id}/search",
        params={"q": "child-only searchable"},
        headers=AUTH,
    )
    assert search.status_code == 200, search.text
    assert [item["session_id"] for item in search.json()["items"]] == [chat.id]

    async with project_reads.database.session() as session:
        assert (
            await session.scalar(select(func.count()).select_from(ProjectOwnershipRow))
            == 0
        )
        assert (
            await session.scalar(select(func.count()).select_from(RuntimeCommandRow))
            == 0
        )


async def test_ownerless_project_chat_search_excludes_other_projects_and_private_chats(
    project_reads,
):
    project = await project_reads.store.create(Engagement(name="Search project"))
    other = await project_reads.store.create(Engagement(name="Other search project"))
    visible = await project_reads.store.create(
        ChatSession(
            engagement_id=project.id,
            title="Visible",
            provider_profile_id="provider",
            model="model",
        )
    )
    hidden = await project_reads.store.create(
        ChatSession(
            engagement_id=project.id,
            title="Side chat",
            provider_profile_id="provider",
            model="model",
            metadata={"side_chat": True},
        )
    )
    foreign = await project_reads.store.create(
        ChatSession(
            engagement_id=other.id,
            title="Foreign",
            provider_profile_id="provider",
            model="model",
        )
    )
    for session in (visible, hidden, foreign):
        await project_reads.store.create(
            ChatMessage(
                engagement_id=session.engagement_id,
                session_id=session.id,
                sequence=1,
                role="user",
                content="distinct needle",
            )
        )

    response = await project_reads.client.get(
        f"/api/v1/chat/projects/{project.id}/search",
        params={"q": "needle"},
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    assert [item["session_id"] for item in response.json()["items"]] == [visible.id]

    wrong_project = await project_reads.client.get(
        f"/api/v1/chat/projects/{project.id}/search",
        params={"session_id": foreign.id},
        headers=AUTH,
    )
    assert wrong_project.status_code == 404


async def test_linked_project_chats_page_active_first_and_skip_empty_projects(
    project_reads,
):
    store = project_reads.store
    parent = await store.create(Engagement(name="Program"))
    for index in range(40):
        await store.create(
            Engagement(name=f"Empty {index:02d}", parent_engagement_id=parent.id)
        )
    busy = await store.create(
        Engagement(name="Busy child", parent_engagement_id=parent.id)
    )
    waiting_child = await store.create(
        Engagement(name="Approvals child", parent_engagement_id=parent.id)
    )
    grandchild = await store.create(
        Engagement(name="Grandchild", parent_engagement_id=busy.id)
    )
    other = await store.create(Engagement(name="Unrelated"))

    async def chat(project, title, **metadata):
        return await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id="provider",
                model="model",
                metadata=metadata,
            )
        )

    # The oldest chat waits for an approval; it must still lead page one.
    needs_you = await chat(waiting_child, "Needs approval")
    running = await chat(busy, "Running chat")
    for session, status in (
        (needs_you, ChatTurnStatus.WAITING_APPROVAL),
        (running, ChatTurnStatus.QUEUED),
    ):
        await store.create(
            ChatTurn(
                engagement_id=session.engagement_id,
                session_id=session.id,
                provider_profile_id="provider",
                model="model",
                status=status,
            )
        )
    idle = [await chat(busy, f"Idle chat {index:02d}") for index in range(12)]
    await chat(busy, "Hidden side chat", side_chat=True)
    await chat(parent, "Parent-owned chat")
    await chat(grandchild, "Grandchild chat")
    await chat(other, "Unrelated chat")

    seen = []
    offset = 0
    pages = 0
    while offset is not None:
        answer = await project_reads.client.get(
            f"/api/v1/chat/projects/{parent.id}/linked-chats",
            params={"offset": offset, "limit": 5},
            headers=AUTH,
        )
        assert answer.status_code == 200, answer.text
        body = answer.json()
        seen.extend(body["items"])
        offset = body["next_offset"]
        pages += 1
    assert pages == 3
    assert [(item["session"]["id"], item["state"]) for item in seen[:2]] == [
        (needs_you.id, "waiting"),
        (running.id, "working"),
    ]
    assert seen[0]["project"] == {"id": waiting_child.id, "name": "Approvals child"}
    assert seen[0]["turn_id"]
    assert [item["session"]["id"] for item in seen[2:]] == [
        session.id for session in reversed(idle)
    ]
    assert {item["state"] for item in seen[2:]} == {"idle"}

    for query, expected in (
        ("idle chat 03", [idle[3].id]),
        ("approvals", [needs_you.id]),
        ("side chat", []),
    ):
        found = await project_reads.client.get(
            f"/api/v1/chat/projects/{parent.id}/linked-chats",
            params={"q": query},
            headers=AUTH,
        )
        assert found.status_code == 200, found.text
        assert [item["session"]["id"] for item in found.json()["items"]] == expected

    first = await project_reads.client.get(
        f"/api/v1/chat/projects/{parent.id}/linked-chats", headers=AUTH
    )
    assert first.headers["etag"]
    unchanged = await project_reads.client.get(
        f"/api/v1/chat/projects/{parent.id}/linked-chats",
        headers={**AUTH, "If-None-Match": first.headers["etag"]},
    )
    assert unchanged.status_code == 304

    empty = await project_reads.client.get(
        f"/api/v1/chat/projects/{other.id}/linked-chats", headers=AUTH
    )
    assert empty.json() == {"items": [], "next_offset": None}

    async with project_reads.database.session() as session:
        assert (
            await session.scalar(select(func.count()).select_from(ProjectOwnershipRow))
            == 0
        )


async def test_butler_board_lists_goal_chats_in_three_sections(project_reads):
    from nebula.v3.domain import (
        Approval,
        ChatGoal,
        ChatGoalStatus,
        EngagementStatus,
        RiskClass,
    )

    store = project_reads.store
    research = await store.create(Engagement(name="Research"))
    bounty = await store.create(Engagement(name="Bounty"))
    archived = await store.create(
        Engagement(name="Old", status=EngagementStatus.ARCHIVED)
    )

    async def chat(project, title, **metadata):
        return await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id="provider",
                model="model",
                metadata=metadata,
            )
        )

    async def turn(session, status, **fields):
        return await store.create(
            ChatTurn(
                engagement_id=session.engagement_id,
                session_id=session.id,
                provider_profile_id="provider",
                model="model",
                status=status,
                **fields,
            )
        )

    async def goal(session, status, **fields):
        if status == ChatGoalStatus.COMPLETED:
            fields.setdefault("completion_summary", "Done")
            fields.setdefault("completion_evidence", [{"kind": "note"}])
        if status == ChatGoalStatus.BLOCKED:
            fields.setdefault("blocked_reason", "Needs a device")
        return await store.create(
            ChatGoal(
                engagement_id=session.engagement_id,
                session_id=session.id,
                objective=f"Goal of {session.title}",
                completion_criteria=["Report"],
                status=status,
                **fields,
            )
        )

    waiting = await chat(research, "Kernel fuzz")
    approval = await store.create(
        Approval(
            engagement_id=research.id,
            run_id="chat-run",
            origin="chat",
            chat_session_id=waiting.id,
            risk_class=RiskClass.HIGH_IMPACT_ACTION,
            exact_request={
                "tool_name": "run_command",
                "arguments": {"command": "make install"},
            },
            policy_rationale="Installs on the host",
            requested_by="model",
        )
    )
    await turn(waiting, ChatTurnStatus.WAITING_APPROVAL, approval_id=approval.id)
    await goal(waiting, ChatGoalStatus.RUNNING)
    working = await chat(bounty, "Fuzz parser")
    await turn(working, ChatTurnStatus.ROUTING)
    await goal(
        working,
        ChatGoalStatus.RUNNING,
        plan=["Build", "Fuzz", "Reproduce"],
        # Twelve turns into the plan's second entry.
        current_step=12,
        active_plan_index=1,
    )
    failed = await chat(bounty, "Symbol fetch")
    await turn(failed, ChatTurnStatus.FAILED, error="Download timed out")
    await goal(failed, ChatGoalStatus.RUNNING)
    between = await chat(bounty, "Between steps")
    await turn(between, ChatTurnStatus.FAILED, error="old failure")
    await turn(between, ChatTurnStatus.COMPLETE)
    await goal(between, ChatGoalStatus.RUNNING)
    paused = await chat(research, "Paused triage")
    await goal(paused, ChatGoalStatus.PAUSED)
    blocked = await chat(bounty, "Blocked repro")
    await goal(blocked, ChatGoalStatus.BLOCKED)
    long_block = await chat(bounty, "Long block")
    await goal(long_block, ChatGoalStatus.BLOCKED, blocked_reason="x " * 60)
    proposal = await chat(research, "Proposed sweep", proposed_by="butler")
    await goal(proposal, ChatGoalStatus.DRAFT)
    completed = [await chat(research, f"Done {index}") for index in range(3)]
    for item in completed:
        await goal(item, ChatGoalStatus.COMPLETED)
    cancelled = await chat(bounty, "Dropped idea")
    await goal(cancelled, ChatGoalStatus.CANCELLED)
    # Never listed: chats without a goal, an operator's unstarted draft,
    # Butler's own chats, side chats, subagents and archived chats or projects.
    no_goal = await chat(research, "No goal at all")
    await turn(no_goal, ChatTurnStatus.ROUTING)
    await goal(await chat(research, "Operator draft"), ChatGoalStatus.DRAFT)
    await goal(
        await chat(research, "Butler", control_assistant=True),
        ChatGoalStatus.RUNNING,
    )
    await goal(await chat(research, "Side", side_chat=True), ChatGoalStatus.RUNNING)
    await goal(
        await chat(research, "Child", subagent_id="subagent-1"),
        ChatGoalStatus.RUNNING,
    )
    await goal(
        await chat(research, "Archived chat", archived_at="2026-11-01T00:00:00Z"),
        ChatGoalStatus.RUNNING,
    )
    hidden = await chat(archived, "Archived project chat")
    await turn(hidden, ChatTurnStatus.ROUTING)
    await goal(hidden, ChatGoalStatus.RUNNING)

    answer = await project_reads.client.get("/api/v1/butler/board", headers=AUTH)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["counts"] == {"active": 4, "idle": 4, "completed": 4}
    assert body["states"] == {"waiting": 2, "working": 1, "failed": 1}
    assert body["projects"] == [
        {
            "id": bounty.id,
            "name": "Bounty",
            "counts": {"active": 3, "idle": 2, "completed": 1},
        },
        {
            "id": research.id,
            "name": "Research",
            "counts": {"active": 1, "idle": 2, "completed": 3},
        },
    ]
    assert [
        (item["title"], item["section"], item["state"]) for item in body["items"]
    ] == [
        ("Kernel fuzz", "active", "waiting"),
        ("Fuzz parser", "active", "working"),
        ("Symbol fetch", "active", "failed"),
        ("Between steps", "active", "idle"),
        ("Proposed sweep", "idle", "waiting"),
        ("Long block", "idle", "idle"),
        ("Blocked repro", "idle", "idle"),
        ("Paused triage", "idle", "idle"),
    ]
    items = {item["title"]: item for item in body["items"]}
    first = items["Kernel fuzz"]
    assert first["project"] == {"id": research.id, "name": "Research"}
    assert first["attention"]["kind"] == "approval"
    assert first["attention"]["action_id"] == approval.id
    assert first["now"] == "Approve run_command: make install"
    assert items["Fuzz parser"]["now"] == "Working"
    assert items["Fuzz parser"]["goal"] == {
        "objective": "Goal of Fuzz parser",
        "status": "running",
        "current_step": 12,
        "plan_length": 3,
        "active_plan_index": 1,
        "revision": 1,
    }
    assert items["Symbol fetch"]["now"] == "Download timed out"
    assert items["Between steps"]["now"] is None
    assert items["Proposed sweep"]["attention"]["kind"] == "proposal"
    assert items["Paused triage"]["now"] == "Paused"
    assert items["Blocked repro"]["now"] == "Blocked: Needs a device"
    assert items["Long block"]["now"] == "Blocked"
    assert body["section"] is None and body["next_offset"] is None
    assert body["truncated"] is False

    # Completed pages on request, in total or in one project.
    page = await project_reads.client.get(
        "/api/v1/butler/board",
        params={"section": "completed", "limit": 2},
        headers=AUTH,
    )
    assert page.status_code == 200, page.text
    first_page = page.json()
    assert first_page["section"] == "completed"
    assert first_page["counts"] == body["counts"]
    assert len(first_page["items"]) == 2 and first_page["next_offset"] == 2
    rest = await project_reads.client.get(
        "/api/v1/butler/board",
        params={"section": "completed", "limit": 2, "offset": 2},
        headers=AUTH,
    )
    assert rest.json()["next_offset"] is None
    seen = first_page["items"] + rest.json()["items"]
    assert {item["session_id"] for item in seen} == {
        cancelled.id,
        *(item.id for item in completed),
    }
    assert {item["now"] for item in seen} == {"Completed", "Cancelled"}
    assert {item["goal"]["status"] for item in seen} == {"completed", "cancelled"}
    in_bounty = await project_reads.client.get(
        "/api/v1/butler/board",
        params={"section": "completed", "project_id": bounty.id},
        headers=AUTH,
    )
    assert [item["title"] for item in in_bounty.json()["items"]] == ["Dropped idea"]
    active_page = await project_reads.client.get(
        "/api/v1/butler/board",
        params={"section": "active", "limit": 3},
        headers=AUTH,
    )
    assert [item["title"] for item in active_page.json()["items"]] == [
        "Kernel fuzz",
        "Fuzz parser",
        "Symbol fetch",
    ]
    assert active_page.json()["next_offset"] == 3
    # The older spelling still pages Idle.
    legacy = await project_reads.client.get(
        "/api/v1/butler/board", params={"state": "idle"}, headers=AUTH
    )
    assert [item["section"] for item in legacy.json()["items"]] == ["idle"] * 4

    found = await project_reads.client.get(
        "/api/v1/butler/board", params={"q": "bounty"}, headers=AUTH
    )
    assert found.json()["counts"] == {"active": 3, "idle": 2, "completed": 1}
    assert [item["title"] for item in found.json()["items"]] == [
        "Fuzz parser",
        "Symbol fetch",
        "Between steps",
        "Long block",
        "Blocked repro",
    ]
    by_title = await project_reads.client.get(
        "/api/v1/butler/board", params={"q": "no goal"}, headers=AUTH
    )
    assert by_title.json()["items"] == [] and by_title.json()["projects"] == []

    unchanged = await project_reads.client.get(
        "/api/v1/butler/board",
        headers={**AUTH, "If-None-Match": answer.headers["etag"]},
    )
    assert unchanged.status_code == 304

    async with project_reads.database.session() as session:
        assert (
            await session.scalar(select(func.count()).select_from(ProjectOwnershipRow))
            == 0
        )


async def test_butler_threads_list_every_project_with_state(project_reads):
    from nebula.v3.domain import EngagementStatus

    store = project_reads.store
    research = await store.create(Engagement(name="Research"))
    bounty = await store.create(Engagement(name="Bounty"))
    archived = await store.create(
        Engagement(name="Old", status=EngagementStatus.ARCHIVED)
    )

    async def thread(project, title, **metadata):
        return await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id="provider",
                model="model",
                metadata={"control_assistant": True, "butler_thread": True, **metadata},
            )
        )

    idle = await thread(research, "Which chats need me?")
    working = await thread(bounty, "Pause the fuzzers")
    await store.create(
        ChatTurn(
            engagement_id=bounty.id,
            session_id=working.id,
            provider_profile_id="provider",
            model="model",
            status=ChatTurnStatus.ROUTING,
        )
    )
    await thread(research, "Archived thread", archived_at="2026-11-01T00:00:00Z")
    await thread(archived, "In an archived project")
    # The project's current Butler conversation is not a thread.
    await store.create(
        ChatSession(
            engagement_id=research.id,
            title="Butler",
            provider_profile_id="provider",
            model="model",
            metadata={"control_assistant": True},
        )
    )

    answer = await project_reads.client.get("/api/v1/butler/threads", headers=AUTH)
    assert answer.status_code == 200, answer.text
    items = {item["session_id"]: item for item in answer.json()["items"]}
    assert set(items) == {idle.id, working.id}
    assert items[working.id]["state"] == "working"
    assert items[working.id]["turn_id"]
    assert items[working.id]["project"] == {"id": bounty.id, "name": "Bounty"}
    assert items[idle.id]["state"] == "idle"


async def test_butler_case_stage_reaches_case_chats_and_goal_cards(project_reads):
    from datetime import timedelta

    from nebula.v3.butler_case_stage import cases_for_goal_chats
    from nebula.v3.domain import ButlerRecoveryCase, ChatGoal, ChatGoalStatus, utc_now

    store = project_reads.store
    project = await store.create(Engagement(name="Bounty"))

    async def chat(title, **metadata):
        return await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id="provider",
                model="model",
                metadata=metadata,
            )
        )

    async def goal(session):
        await store.create(
            ChatGoal(
                engagement_id=project.id,
                session_id=session.id,
                objective=f"Goal of {session.title}",
                completion_criteria=["Report"],
                status=ChatGoalStatus.RUNNING,
            )
        )

    sequence = iter(range(1, 100))

    async def case(source, status, **fields):
        number = next(sequence)
        return await store.create(
            ButlerRecoveryCase(
                id=f"case-{number}",
                engagement_id=project.id,
                trigger="immediate",
                signal="goal.blocked",
                source_event_id=f"event-{number}",
                source_event_sequence=number,
                source_session_id=source.id if source else None,
                authority_revision=1,
                summary="Goal blocked",
                status=status,
                **fields,
            )
        )

    butler = await chat("Butler", control_assistant=True)
    blocked = await chat("Blocked goal")
    await goal(blocked)
    repaired = await chat("Repaired goal")
    await goal(repaired)
    dropped = await chat("Dropped case goal")
    await goal(dropped)
    plain = await chat("Quiet goal")
    await goal(plain)

    # A case Butler resolved earlier is superseded by the newer open one.
    await case(blocked, "resolved")
    open_case = await case(blocked, "needs_attention")
    investigation = await chat(
        "Butler check · Goal blocked",
        control_assistant=True,
        butler_initiated=True,
        butler_recovery_case_id=open_case.id,
    )
    open_case = await store.update(
        ButlerRecoveryCase,
        open_case.id,
        {"investigation_session_id": investigation.id},
        expected_revision=open_case.revision,
    )
    resolved = await case(repaired, "resolved")
    await case(dropped, "cancelled")
    orphan = await chat(
        "Butler check · deleted case",
        control_assistant=True,
        butler_initiated=True,
        butler_recovery_case_id="case-missing",
    )

    listed = await project_reads.client.get(
        "/api/v1/chat-sessions",
        params={"engagement_id": project.id},
        headers=AUTH,
    )
    single = await project_reads.client.get(
        f"/api/v1/chat-sessions/{investigation.id}", headers=AUTH
    )
    assert listed.status_code == single.status_code == 200, listed.text
    by_id = {item["id"]: item["metadata"] for item in listed.json()}
    assert by_id[investigation.id]["butler_case_status"] == "needs_attention"
    assert single.json()["metadata"]["butler_case_status"] == "needs_attention"
    # Only case chats carry a stage, and a missing case leaves none.
    assert "butler_case_status" not in by_id[butler.id]
    assert "butler_case_status" not in by_id[orphan.id]
    assert "butler_case_status" not in by_id[blocked.id]
    # The stage is read-time only; nothing is written to the chat.
    stored = await store.get(ChatSession, investigation.id)
    assert "butler_case_status" not in stored.metadata

    board = await project_reads.client.get("/api/v1/butler/board", headers=AUTH)
    assert board.status_code == 200, board.text
    cards = {item["session_id"]: item for item in board.json()["items"]}
    assert cards[blocked.id]["butler_case"] == {
        "id": open_case.id,
        "status": "needs_attention",
        "session_id": investigation.id,
        "updated_at": cards[blocked.id]["butler_case"]["updated_at"],
    }
    assert cards[repaired.id]["butler_case"]["status"] == "resolved"
    assert cards[dropped.id]["butler_case"] is None
    assert cards[plain.id]["butler_case"] is None

    # A resolved case stops showing on its goal after a day; open ones stay.
    async with store.database.session() as database:
        later = await cases_for_goal_chats(
            database,
            [blocked.id, repaired.id],
            [project.id],
            now=resolved.updated_at + timedelta(hours=25),
        )
    assert set(later) == {blocked.id}
    assert later[blocked.id]["status"] == "needs_attention"
    assert utc_now() - resolved.updated_at < timedelta(hours=1)


async def test_chat_work_stage_comes_from_its_newest_open_assigned_item(project_reads):
    from nebula.v3.domain import ChatGoal, ChatGoalStatus, WorkItem, WorkStage

    store = project_reads.store
    project = await store.create(
        Engagement(
            name="Staged",
            work_stages=[
                WorkStage(key="recon", label="Recon"),
                WorkStage(key="validation", label="Validation"),
            ],
        )
    )

    async def chat(title):
        session = await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id="provider",
                model="model",
            )
        )
        await store.create(
            ChatGoal(
                engagement_id=project.id,
                session_id=session.id,
                objective=f"Goal of {title}",
                completion_criteria=["Report"],
                status=ChatGoalStatus.RUNNING,
            )
        )
        return session

    async def item(session, stage, status="in_progress"):
        return await store.create(
            WorkItem(
                engagement_id=project.id,
                title=f"Item {stage} {status}",
                assignee_session_id=session.id,
                stage=stage,
                status=status,
            )
        )

    two = await chat("Two items")
    await item(two, "recon")
    newer = await item(two, "validation", status="blocked")
    finished = await chat("Only done")
    await item(finished, "validation", status="done")
    unlisted = await chat("Unlisted stage")
    await item(unlisted, "disposition")
    unstaged = await chat("No stage")
    await item(unstaged, None)
    plain = await chat("Not assigned")

    listed = await project_reads.client.get(
        "/api/v1/chat-sessions", params={"engagement_id": project.id}, headers=AUTH
    )
    single = await project_reads.client.get(
        f"/api/v1/chat-sessions/{two.id}", headers=AUTH
    )
    board = await project_reads.client.get("/api/v1/butler/board", headers=AUTH)
    assert listed.status_code == single.status_code == board.status_code == 200
    expected = {
        "key": "validation",
        "label": "Validation",
        "item_id": newer.id,
        "item_title": newer.title,
        "item_status": "blocked",
    }
    metadata = {row["id"]: row["metadata"] for row in listed.json()}
    assert metadata[two.id]["work_stage"] == expected
    assert single.json()["metadata"]["work_stage"] == expected
    for session in (finished, unlisted, unstaged, plain):
        assert "work_stage" not in metadata[session.id], session.title
    cards = {row["session_id"]: row for row in board.json()["items"]}
    assert cards[two.id]["work_stage"] == expected
    assert cards[plain.id]["work_stage"] is None
    # Read time only: the chat itself is unchanged.
    assert "work_stage" not in (await store.get(ChatSession, two.id)).metadata


async def test_chat_work_stage_uses_the_nearest_ancestors_stages(project_reads):
    """A research subproject without its own stages labels from its parent's."""
    from nebula.v3.domain import ChatGoal, ChatGoalStatus, WorkItem, WorkStage

    store = project_reads.store
    root = await store.create(
        Engagement(
            name="Research root",
            work_stages=[
                WorkStage(key="recon", label="Recon"),
                WorkStage(key="lanes", label="Lanes"),
            ],
        )
    )
    middle = await store.create(
        Engagement(name="Research group", parent_engagement_id=root.id)
    )
    inherits = await store.create(
        Engagement(name="Research folder", parent_engagement_id=middle.id)
    )
    owns = await store.create(
        Engagement(
            name="Own stages",
            parent_engagement_id=root.id,
            work_stages=[WorkStage(key="triage", label="Triage")],
        )
    )

    async def staged_chat(project, stage):
        session = await store.create(
            ChatSession(
                engagement_id=project.id,
                title=f"{project.name} goal",
                provider_profile_id="provider",
                model="model",
            )
        )
        await store.create(
            ChatGoal(
                engagement_id=project.id,
                session_id=session.id,
                objective=f"Goal in {project.name}",
                completion_criteria=["Report"],
                status=ChatGoalStatus.RUNNING,
            )
        )
        item = await store.create(
            WorkItem(
                engagement_id=project.id,
                title=f"{project.name} status",
                assignee_session_id=session.id,
                stage=stage,
                status="in_progress",
            )
        )
        return session, item

    inherited, inherited_item = await staged_chat(inherits, "lanes")
    own, _own_item = await staged_chat(owns, "triage")
    # A project's own stages replace its parent's; the parent's keys do not apply.
    shadowed, _shadowed_item = await staged_chat(owns, "recon")

    listed = await project_reads.client.get(
        "/api/v1/chat-sessions", params={"engagement_id": inherits.id}, headers=AUTH
    )
    single = await project_reads.client.get(
        f"/api/v1/chat-sessions/{inherited.id}", headers=AUTH
    )
    board = await project_reads.client.get("/api/v1/butler/board", headers=AUTH)
    own_listed = await project_reads.client.get(
        "/api/v1/chat-sessions", params={"engagement_id": owns.id}, headers=AUTH
    )
    assert {
        listed.status_code,
        single.status_code,
        board.status_code,
        own_listed.status_code,
    } == {200}
    expected = {
        "key": "lanes",
        "label": "Lanes",
        "item_id": inherited_item.id,
        "item_title": inherited_item.title,
        "item_status": "in_progress",
    }
    assert listed.json()[0]["metadata"]["work_stage"] == expected
    assert single.json()["metadata"]["work_stage"] == expected
    cards = {row["session_id"]: row for row in board.json()["items"]}
    assert cards[inherited.id]["work_stage"] == expected
    metadata = {row["id"]: row["metadata"] for row in own_listed.json()}
    assert metadata[own.id]["work_stage"]["label"] == "Triage"
    assert "work_stage" not in metadata[shadowed.id]

    # A parent's Subprojects list carries the same stage for each chat.
    rows = {}
    for parent in (middle, root):
        linked = await project_reads.client.get(
            f"/api/v1/chat/projects/{parent.id}/linked-chats", headers=AUTH
        )
        assert linked.status_code == 200, linked.text
        rows.update((item["session"]["id"], item) for item in linked.json()["items"])
    assert rows[inherited.id]["session"]["metadata"]["work_stage"] == expected
    assert rows[own.id]["session"]["metadata"]["work_stage"]["label"] == "Triage"
    assert "work_stage" not in rows[shadowed.id]["session"]["metadata"]


async def test_butler_board_filters_and_counts_goal_chats_by_work_stage(
    project_reads, monkeypatch
):
    """The board narrows to chosen stage labels across projects, or to no stage."""
    from nebula.v3.domain import ChatGoal, ChatGoalStatus, WorkItem, WorkStage

    store = project_reads.store
    parent = await store.create(
        Engagement(
            name="Pipeline",
            work_stages=[
                WorkStage(key="recon", label="Recon"),
                WorkStage(key="lanes", label="Lanes"),
                WorkStage(key="validate", label="Validation"),
            ],
        )
    )
    # A subproject without stages inherits its parent's labels.
    child = await store.create(
        Engagement(name="Pipeline child", parent_engagement_id=parent.id)
    )
    # Another project spells the same stage with its own key and case.
    other = await store.create(
        Engagement(
            name="Other pipeline",
            work_stages=[
                WorkStage(key="first", label="recon"),
                WorkStage(key="check", label="Validation"),
            ],
        )
    )

    async def goal_chat(project, title, stage, status=ChatGoalStatus.RUNNING):
        session = await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id="provider",
                model="model",
            )
        )
        await store.create(
            ChatGoal(
                engagement_id=project.id,
                session_id=session.id,
                objective=f"Goal of {title}",
                completion_criteria=["Report"],
                status=status,
            )
        )
        if stage is not None:
            await store.create(
                WorkItem(
                    engagement_id=project.id,
                    title=f"{title} status",
                    assignee_session_id=session.id,
                    stage=stage,
                    status="in_progress",
                )
            )
        return session

    recon = await goal_chat(parent, "Parent recon", "recon")
    child_recon = await goal_chat(child, "Child recon", "recon")
    other_recon = await goal_chat(other, "Other recon", "first")
    lanes_idle = await goal_chat(child, "Paused lanes", "lanes", ChatGoalStatus.PAUSED)
    validation = await goal_chat(other, "Other validation", "check")
    plain = await goal_chat(parent, "No stage", None)
    plain_idle = await goal_chat(other, "Paused no stage", None, ChatGoalStatus.PAUSED)

    async def board(**params):
        answer = await project_reads.client.get(
            "/api/v1/butler/board", params=params, headers=AUTH
        )
        assert answer.status_code == 200, answer.text
        return answer.json()

    def ids(body):
        return {item["session_id"] for item in body["items"]}

    everything = await board()
    assert ids(everything) == {
        recon.id,
        child_recon.id,
        other_recon.id,
        lanes_idle.id,
        validation.id,
        plain.id,
        plain_idle.id,
    }
    # Stage counts span projects by label, in the projects' stage order.
    assert everything["stages"] == [
        {"label": "Recon", "counts": {"active": 3, "idle": 0, "completed": 0}},
        {"label": "Lanes", "counts": {"active": 0, "idle": 1, "completed": 0}},
        {"label": "Validation", "counts": {"active": 1, "idle": 0, "completed": 0}},
    ]
    assert everything["no_stage"] == {"active": 1, "idle": 1, "completed": 0}

    # One label, any case, matches every project's stage of that name.
    recon_only = await board(stage="RECON")
    assert ids(recon_only) == {recon.id, child_recon.id, other_recon.id}
    assert recon_only["counts"] == {"active": 3, "idle": 0, "completed": 0}
    assert {
        project["id"]: project["counts"]["active"] for project in recon_only["projects"]
    } == {parent.id: 1, child.id: 1, other.id: 1}
    # Counts per stage ignore the stage filter, so other choices stay visible.
    assert recon_only["stages"] == everything["stages"]
    # The header's turn states stay unfiltered: a filter never hides who waits.
    assert recon_only["states"] == everything["states"]

    several = await board(stage=["Lanes", "Validation"], no_stage="true")
    assert ids(several) == {lanes_idle.id, validation.id, plain.id, plain_idle.id}
    assert several["counts"] == {"active": 2, "idle": 2, "completed": 0}

    unstaged_idle = await board(no_stage="true", section="idle")
    assert ids(unstaged_idle) == {plain_idle.id}
    assert unstaged_idle["counts"]["idle"] == 1

    # The filter combines with the search, which also narrows the stage counts.
    searched = await board(stage="Recon", q="pipeline child")
    assert ids(searched) == {child_recon.id}
    assert searched["stages"] == [
        {"label": "Recon", "counts": {"active": 1, "idle": 0, "completed": 0}},
        {"label": "Lanes", "counts": {"active": 0, "idle": 1, "completed": 0}},
    ]

    unknown = await board(stage="Shipping")
    assert unknown["items"] == []
    assert unknown["counts"] == {"active": 0, "idle": 0, "completed": 0}

    # Explicit Active pages include goals beyond the capped poll. Their stable
    # order keeps the same stage-selected goal from moving due to turn activity.
    monkeypatch.setattr("nebula.v3.butler_board.MAX_SECTION_ITEMS", 1)
    assert (await board())["truncated"] is True
    expected = sorted([recon.id, child_recon.id, other_recon.id])
    for offset, session_id in enumerate(expected):
        page = await board(
            stage="Recon", section="active", offset=offset, limit=1, order="chat_id"
        )
        assert ids(page) == {session_id}
        assert page["counts"]["active"] == 3
        assert page["truncated"] is False
        assert page["next_offset"] == (offset + 1 if offset < 2 else None)


async def test_butler_check_ins_list_posted_checks_across_projects(project_reads):
    from datetime import timedelta

    from nebula.v3.butler_check_summary import GLOBAL_SIGNAL
    from nebula.v3.domain import ButlerRecoveryCase, EngagementStatus, utc_now

    store = project_reads.store
    research = await store.create(Engagement(name="Research"))
    beta = await store.create(Engagement(name="Beta"))
    archived = await store.create(
        Engagement(name="Old", status=EngagementStatus.ARCHIVED)
    )
    goal_chat = await store.create(
        ChatSession(
            engagement_id=beta.id,
            title="Sample parser run",
            provider_profile_id="provider",
            model="model",
        )
    )
    now = utc_now()
    sequence = iter(range(1, 100))

    async def case(project, status, minutes, **fields):
        number = next(sequence)
        fields.setdefault("summary_post", {"state": "queued", "reason": "x"})
        return await store.create(
            ButlerRecoveryCase(
                id=f"check-{number}",
                engagement_id=project.id,
                trigger="immediate",
                signal=fields.pop("signal", "goal.blocked"),
                source_event_id=f"event-{number}",
                source_event_sequence=number,
                authority_revision=1,
                summary=fields.pop("summary", f"Check {number}"),
                status=status,
                finished_at=now - timedelta(minutes=minutes),
                **fields,
            )
        )

    blocked = await case(
        beta,
        "needs_attention",
        5,
        summary='goal "Sample parser run" blocked',
        source_session_id=goal_chat.id,
        investigation_session_id="check-chat",
        check_summary="## Outcome: Waiting for an operator decision\n\nSample parser run waits on its next step.",
    )
    resolved = await case(research, "resolved", 30, outcome="Restarted the build.")
    nebula = await case(
        research,
        "resolved",
        60,
        signal=GLOBAL_SIGNAL,
        check_summary="All quiet.",
        goal_checklist_started_at=now,
        held_goal_count=1,
        goal_checklist_projects=[
            {"project_id": research.id, "name": "Research", "status": "active"},
            {"project_id": beta.id, "name": "Beta at check time", "status": "active"},
        ],
        goal_checklist=[
            {
                "goal_id": "goal-one",
                "project_id": research.id,
                "project_name": "Research",
                "session_id": "chat-one",
                "title": "Research one",
                "objective": "Research one",
                "status": "running",
                "revision": 2,
                "review": {
                    "verdict": "no_action_needed",
                    "evidence": "Core shows progress.",
                    "next_step": "Continue.",
                },
            },
            {
                "goal_id": "goal-two",
                "project_id": research.id,
                "project_name": "Research",
                "session_id": "chat-two",
                "title": "Research two",
                "objective": "Research two",
                "status": "paused",
                "revision": 3,
                "review": None,
            },
        ],
    )
    full_queue = await case(
        beta,
        "uncertain",
        90,
        summary_post={"state": "skipped", "reason": "queue_full"},
    )
    legacy = await case(
        research, "cancelled", 120, summary_post=None, check_summary="Superseded."
    )
    # Left out: not posted, unfinished, too old, or in an archived project.
    await case(
        research,
        "resolved",
        10,
        summary_post={"state": "skipped", "reason": "no_change"},
    )
    await case(research, "resolved", 10, summary_post=None)
    await store.create(
        ButlerRecoveryCase(
            id="open-check",
            engagement_id=research.id,
            trigger="immediate",
            signal="goal.blocked",
            source_event_id="event-open",
            source_event_sequence=99,
            authority_revision=1,
            summary="Still investigating",
            status="investigating",
        )
    )
    live = await store.create(
        ButlerRecoveryCase(
            engagement_id=research.id,
            trigger="periodic",
            signal=GLOBAL_SIGNAL,
            source_event_id="scheduled-live",
            source_event_sequence=100,
            authority_revision=1,
            summary="Live scheduled check",
            status="investigating",
            started_at=now - timedelta(minutes=4),
            investigation_session_id="live-check-chat",
        )
    )
    old = await case(beta, "resolved", 60 * 24 * 10)
    await case(archived, "resolved", 5)

    answer = await project_reads.client.get("/api/v1/butler/check-ins", headers=AUTH)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert [item["id"] for item in body["items"]] == [
        blocked.id,
        resolved.id,
        nebula.id,
        full_queue.id,
        legacy.id,
    ]
    assert body["counts"] == {
        "all": 5,
        "resolved": 2,
        "needs_attention": 1,
        "uncertain": 1,
        "cancelled": 1,
    }
    assert body["running_check"] == {
        "id": live.id,
        "project_id": research.id,
        "status": "investigating",
        "started_at": live.model_dump(mode="json")["started_at"],
        "check_session_id": "live-check-chat",
    }
    first = body["items"][0]
    assert first["project"] == {"id": beta.id, "name": "Beta"}
    assert first["result"] == "Outcome: Waiting for an operator decision"
    assert first["source_session"] == {"id": goal_chat.id, "title": "Sample parser run"}
    assert first["check_url"].endswith("session=check-chat")
    assert body["items"][1]["result"] == "Restarted the build."
    assert body["items"][2]["scope"] == "nebula"
    assert first["goal_coverage"] is None
    assert body["items"][2]["goal_coverage"]["projects"] == [
        {"id": research.id, "name": "Research"},
        {"id": beta.id, "name": "Beta at check time"},
    ]
    assert body["items"][2]["goal_coverage"]["missing_goal_ids"] == ["goal-two"]
    assert body["items"][2]["goal_coverage"]["held_excluded"] == 1
    assert body["items"][2]["goal_coverage"]["goals"][0]["goal_id"] == "goal-one"

    narrowed = await project_reads.client.get(
        "/api/v1/butler/check-ins",
        params={"project_id": beta.id, "status": ["needs_attention", "uncertain"]},
        headers=AUTH,
    )
    body = narrowed.json()
    assert [item["id"] for item in body["items"]] == [blocked.id, full_queue.id]
    assert body["counts"]["all"] == 2 and body["total"] == 2
    assert body["running_check"]["id"] == live.id

    month = await project_reads.client.get(
        "/api/v1/butler/check-ins", params={"days": 30, "limit": 1}, headers=AUTH
    )
    body = month.json()
    assert body["counts"]["all"] == 6 and body["total"] == 6
    assert len(body["items"]) == 1
    assert old.id not in [item["id"] for item in body["items"]]

    await store.update(
        ButlerRecoveryCase,
        live.id,
        {
            "status": "resolved",
            "finished_at": now,
            "summary_post": {"state": "queued", "reason": "summary_or_decision"},
        },
        expected_revision=live.revision,
    )
    finished = await project_reads.client.get(
        "/api/v1/butler/check-ins",
        headers={**AUTH, "If-None-Match": answer.headers["ETag"]},
    )
    assert finished.status_code == 200
    assert finished.json()["running_check"] is None
    assert finished.json()["items"][0]["id"] == live.id


async def test_session_activity_decodes_only_chats_with_unfinished_turns(
    project_reads,
):
    from sqlalchemy import event

    store = project_reads.store
    project = await store.create(Engagement(name="Many chats"))

    async def chat(title, **metadata):
        return await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id="provider",
                model="model",
                metadata=metadata,
            )
        )

    idle = await chat("Idle")
    busy = await chat("Busy")
    await chat("Popup", temporary_assistant=True)
    await chat("Side", side_chat=True)
    turn = await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=busy.id,
            provider_profile_id="provider",
            model="model",
            status=ChatTurnStatus.QUEUED,
        )
    )
    session_rows: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        values = (
            parameters.values() if isinstance(parameters, dict) else parameters or ()
        )
        if (
            statement.lstrip().startswith("SELECT")
            and "entities.payload" in statement.partition("FROM")[0]
            and "chat_sessions" in list(values)
        ):
            session_rows.append(statement)

    engine = project_reads.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        activity = await project_reads.client.get(
            "/api/v1/chat/session-activity",
            params={"engagement_id": project.id},
            headers=AUTH,
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert activity.status_code == 200, activity.text
    assert activity.json() == [
        {"session_id": idle.id, "state": "idle", "turn_id": None},
        {"session_id": busy.id, "state": "working", "turn_id": turn.id},
    ]
    # The poll lists every chat; it must not read and decode each chat record.
    assert session_rows == []


async def test_butler_check_ins_refreshes_after_linked_reply_is_saved(project_reads):
    from datetime import timedelta

    from nebula.v3.domain import ButlerRecoveryCase, utc_now

    store = project_reads.store
    project = await store.create(Engagement(name="Build review"))
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Build",
            provider_profile_id="provider",
            model="model",
        )
    )
    turn = await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=chat.id,
            provider_profile_id="provider",
            model="model",
        )
    )
    await store.create(
        ButlerRecoveryCase(
            engagement_id=project.id,
            trigger="immediate",
            signal="goal.blocked",
            source_event_id="fixture-event",
            source_event_sequence=1,
            authority_revision=1,
            status="uncertain",
            summary="Build check",
            outcome="The check timed out.",
            finished_at=utc_now() - timedelta(seconds=1),
            summary_post={"state": "queued", "reason": "summary_or_decision"},
            dialogue_pending_turns=[
                {"turn_id": turn.id, "project_id": project.id, "session_id": chat.id}
            ],
        )
    )
    client = project_reads.client
    path = "/api/v1/butler/check-ins"
    before = await client.get(path, headers=AUTH)
    assert before.json()["items"][0]["outcome"] == "The check timed out."
    headers = {**AUTH, "If-None-Match": before.headers["ETag"]}
    assert (await client.get(path, headers=headers)).status_code == 304

    reply = await store.create(
        ChatMessage(
            engagement_id=project.id,
            session_id=chat.id,
            role="assistant",
            sequence=1,
            content="The build finished.",
        )
    )
    await store.update(
        ChatTurn,
        turn.id,
        {"status": ChatTurnStatus.COMPLETE, "final_message_id": reply.id},
        expected_revision=turn.revision,
    )
    after = await client.get(path, headers=headers)
    assert after.status_code == 200
    assert after.json()["items"][0]["outcome"] == (
        "The main agent replied after this check closed. The check timed out."
    )
    assert after.json()["items"][0]["status"] == "uncertain"


async def test_butler_threads_answered_only_when_butler_replied_last(project_reads):
    from nebula.v3.domain import ChatMessage, ChatRole

    store = project_reads.store
    project = await store.create(Engagement(name="Bounty"))

    async def thread(title, *roles, retract_last=False):
        session = await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id="provider",
                model="model",
                metadata={"control_assistant": True, "butler_thread": True},
            )
        )
        for sequence, role in enumerate(roles, start=1):
            retracted = retract_last and sequence == len(roles)
            await store.create(
                ChatMessage(
                    engagement_id=project.id,
                    session_id=session.id,
                    sequence=sequence,
                    role=role,
                    content=f"{role} {sequence}",
                    metadata={"retracted_at": "2026-12-01T00:00:00Z"}
                    if retracted
                    else {},
                )
            )
        return session

    user, assistant = ChatRole.USER, ChatRole.ASSISTANT
    # Created, but its first turn was refused before the question was saved.
    unstarted = await thread("what is the status of this goal?")
    unanswered = await thread("Pause the fuzzers", user, assistant, user)
    answered = await thread("Which chats need me?", user, assistant)
    retracted = await thread("Edited answer", user, assistant, retract_last=True)

    answer = await project_reads.client.get("/api/v1/butler/threads", headers=AUTH)
    assert answer.status_code == 200, answer.text
    items = {item["session_id"]: item for item in answer.json()["items"]}
    assert {key: items[key]["state"] for key in items} == dict.fromkeys(items, "idle")
    assert items[unstarted.id]["answered"] is False
    assert items[unanswered.id]["answered"] is False
    assert items[answered.id]["answered"] is True
    assert items[retracted.id]["answered"] is False


async def test_chat_attention_reads_idle_projects_without_starting_them(project_reads):
    store = project_reads.store
    project = await store.create(Engagement(name="Idle"))
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Waiting chat",
            provider_profile_id="provider",
            model="model",
        )
    )
    turn = await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=chat.id,
            provider_profile_id="provider",
            model="model",
            status=ChatTurnStatus.WAITING_APPROVAL,
        )
    )
    approval = await store.create(
        Approval(
            engagement_id=project.id,
            run_id=turn.id,
            origin=ToolCallOrigin.CHAT,
            chat_session_id=chat.id,
            chat_turn_id=turn.id,
            risk_class=RiskClass.NETWORK_ACTION,
            exact_request={"tool_name": "safe.scan"},
            policy_rationale="review",
            requested_by="chat-assistant",
        )
    )

    listed = await project_reads.client.get("/api/v1/chat/attention", headers=AUTH)

    assert listed.status_code == 200, listed.text
    assert [
        (item["kind"], item["action_id"], item["engagement_name"], item["session_id"])
        for item in listed.json()
    ] == [("approval", approval.id, "Idle", chat.id)]
    unchanged = await project_reads.client.get(
        "/api/v1/chat/attention",
        headers={**AUTH, "If-None-Match": listed.headers["ETag"]},
    )
    assert unchanged.status_code == 304
    async with store.database.session() as session:
        assert not await session.scalar(
            select(func.count()).select_from(ProjectOwnershipRow)
        )
        assert not await session.scalar(
            select(func.count()).select_from(RuntimeCommandRow)
        )
