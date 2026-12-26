"""Linked memory over time: restated cards, off periods, reopened goals.

Each test drives the real curator and helper code; only the model is scripted.
"""

import asyncio
import json
import re

import pytest
from sqlalchemy import update

from nebula.v3.database import LinkedMemoryCardRow, LinkedMemoryGoalRunRow
from nebula.v3.domain import (
    ChatGoal,
    ChatGoalStatus,
    ChatMessage,
    ChatRole,
    ChatSession,
)
from nebula.v3.execution_scope import execution_context
from nebula.v3.linked_memory import LinkedMemoryStore, LinkedMemoryWrite
from nebula.v3.linked_memory_helper import build_prompt, fit_chunk
from nebula.v3.linked_memory_rules import KILL_SWITCH_ENV
from nebula.v3.providers import ProviderOverloadedError
from tests.v3.async_test_support import (
    close_database_handles as close_database_handles,
)
from tests.v3.test_execution_scope import (
    anyio_backend as anyio_backend,
    execution as execution,
)
from tests.v3.test_linked_memory import (
    CurationProvider,
    _curator,
    _enable,
    _finish,
    _goal_chat,
    _project,
)
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

EMPTY = '{"cards": []}'


class ScriptedProvider(CurationProvider):
    """Runs a hook during each call, as slow live work would."""

    def __init__(self, answer=EMPTY, during=None):
        super().__init__(answer)
        self.during = during

    async def complete(self, request):
        response = await super().complete(request)
        if self.during is not None:
            await self.during(len(self.requests))
        return response

    @property
    def prompts(self):
        return [request.messages[0].content for request in self.requests]


async def _stage(store, stage):
    memory = LinkedMemoryStore(store)
    current = await memory.settings("project")
    await memory.write_settings(
        "project",
        LinkedMemoryWrite(
            stage=stage,
            expected_revision=current.revision,
            confirm_inject=stage == "inject",
        ),
        actor="test",
    )


async def _say(store, session_id, sequence, text, role=ChatRole.ASSISTANT):
    await store.create(
        ChatMessage(
            engagement_id="project",
            session_id=session_id,
            sequence=sequence,
            role=role,
            content=text,
        )
    )


async def _reopen(store, goal):
    current = await store.get(ChatGoal, goal.id)
    return await store.update(
        ChatGoal,
        goal.id,
        {
            "status": ChatGoalStatus.PAUSED,
            "completed_at": None,
            "completion_summary": None,
            "completion_evidence": [],
        },
        expected_revision=current.revision,
    )


async def _run(curator):
    curator.wake("project")
    await asyncio.wait_for(curator._projects["project"].task, timeout=20)


# A: a superseded card that is stated again ----------------------------------


def _card(key, summary, *, authority="operator_statement", quarantined=False, **extra):
    return {
        "key": key,
        "kind": "decision",
        "title": "Test API",
        "summary": summary,
        "applies_when": None,
        "authority": authority,
        "quarantined": quarantined,
        "source": {"kind": "chat_message", "ref": {}, "excerpt": f"{key} {summary}"},
        **extra,
    }


def _supersedes(key, target):
    return {
        "from": key,
        "to": target,
        "type": "supersedes",
        "state": "accepted",
        "reason": "changed",
        "basis": "state_change",
    }


class Cards:
    def __init__(self, store, project_id="project"):
        self.memory = LinkedMemoryStore(store)
        self.project_id = project_id
        self.run = None
        self.count = 0

    async def commit(self, card, replaces=None):
        if self.run is None:
            self.run = await self.memory.create_run(
                self.project_id, "goal", ["session"]
            )
        self.count += 1
        links = []
        if replaces is not None:
            old = await self.find(replaces)
            links = [_supersedes(card["key"], old["id"])]
        self.run, counts = await self.memory.commit_chunk(
            self.run,
            cards=[card],
            links=links,
            position={"session": 0, "after": self.count},
            usage={},
            model="model",
        )
        return counts

    async def find(self, summary):
        cards = await self.memory.cards(self.project_id)
        return next(card for card in cards if card["summary"] == summary)

    async def states(self):
        return {
            card["summary"]: card["state"]
            for card in await self.memory.cards(self.project_id)
        }


async def test_a_decision_that_goes_back_and_forth_keeps_its_last_card_active(tmp_path):
    cards = Cards(await _project(tmp_path))
    await cards.commit(_card("n1", "staging"))
    await cards.commit(_card("n2", "production"), "staging")
    counts = await cards.commit(
        _card("n3", "staging", applies_when="testing"), "production"
    )
    assert await cards.states() == {"staging": "active", "production": "superseded"}
    assert counts["reactivated"] == 1
    assert (await cards.find("staging"))["applies_when"] == "testing"

    # The link production -> staging is already saved; it still applies.
    await cards.commit(_card("n4", "production"), "staging")
    assert await cards.states() == {"staging": "superseded", "production": "active"}


async def test_weaker_or_quarantined_evidence_restores_no_card(tmp_path):
    cards = Cards(await _project(tmp_path))
    await cards.commit(_card("n1", "staging", authority="agent_inference"))
    await cards.commit(_card("n2", "production"), "staging")
    # Replaced again: the operator's newest word is two links away.
    await cards.commit(_card("n3", "local"), "production")
    replaced = {"staging": "superseded", "production": "superseded", "local": "active"}

    await cards.commit(_card("n4", "staging", authority="agent_inference"))
    assert await cards.states() == replaced
    await cards.commit(_card("n5", "staging", quarantined=True))
    assert await cards.states() == replaced

    # The operator's own word alone may be a recap of what was replaced.
    await cards.commit(_card("n6", "staging"))
    assert await cards.states() == replaced
    # Linked to what replaced it, it is restored with the operator's authority.
    await cards.commit(_card("n7", "staging"), "local")
    assert await cards.states() == {
        "staging": "active",
        "production": "superseded",
        "local": "superseded",
    }
    assert (await cards.find("staging"))["authority"] == "operator_statement"


async def test_a_recap_leaves_one_current_decision(tmp_path):
    cards = Cards(await _project(tmp_path))
    await cards.commit(_card("n1", "staging"))
    await cards.commit(_card("n2", "production"), "staging")
    decided = {"staging": "superseded", "production": "active"}

    # "We moved from staging to production", in either order.
    await cards.commit(_card("n3", "staging"))
    await cards.commit(_card("n4", "production"))
    assert await cards.states() == decided
    # The recap is kept as evidence.
    assert len((await cards.find("staging"))["sources"]) == 2


async def test_a_return_must_retire_every_card_that_replaced_it(tmp_path):
    cards = Cards(await _project(tmp_path))
    await cards.commit(_card("n1", "staging"))
    await cards.commit(_card("n2", "production"), "staging")
    # A second card also replaced staging.
    await cards.commit(_card("n3", "local"), None)
    old, local = await cards.find("staging"), await cards.find("local")
    await cards.commit(_card("n4", "local"), "staging")
    before = {"staging": "superseded", "production": "active", "local": "active"}
    assert await cards.states() == before

    # One of the two is not enough, and a card that stays replaced retires none.
    await cards.commit(_card("n5", "staging"), "production")
    assert await cards.states() == before
    production = await cards.find("production")
    cards.run, _ = await cards.memory.commit_chunk(
        cards.run,
        cards=[_card("n6", "staging")],
        links=[_supersedes("n6", card["id"]) for card in (production, local)],
        position={"session": 0, "after": 9},
        usage={},
        model="model",
    )
    assert await cards.states() == {
        "staging": "active",
        "production": "superseded",
        "local": "superseded",
    }
    assert (await cards.find("staging"))["id"] == old["id"]


async def test_a_curated_return_can_link_what_replaced_the_old_decision(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    cards = Cards(store)
    await cards.commit(_card("n1", "staging"))
    await cards.commit(_card("n2", "production"), "staging")

    class Returning(ScriptedProvider):
        async def complete(self, request):
            # The model can only name a card its prompt shows.
            shown = re.search(
                r"\[(k\d)\][^\n]*Test API: production", request.messages[0].content
            )
            proposal = {
                "kind": "decision",
                "title": "Test API",
                "summary": "staging",
                "evidence": {"ref": "e1", "quote": "production is out of scope"},
                "links": [{"to": shown[1], "type": "supersedes", "reason": "back"}],
            }
            self.answer = json.dumps({"cards": [proposal]})
            return await super().complete(request)

    provider = Returning()
    await _finish(store, await _goal_chat(store))
    await _run(_curator(store, provider, tmp_path))

    assert len(provider.requests) == 1
    assert "returned to an earlier choice" in provider.requests[0].instructions
    assert await cards.states() == {"staging": "active", "production": "superseded"}


@pytest.mark.parametrize("state", ["quarantined", "retracted", "contradicted"])
async def test_a_withdrawn_card_stays_withdrawn_when_stated_again(tmp_path, state):
    cards = Cards(await _project(tmp_path))
    await cards.commit(_card("n1", "staging"))
    async with cards.memory.database.session() as session:
        await session.execute(update(LinkedMemoryCardRow).values(state=state))
    await cards.commit(_card("n2", "staging"))
    assert await cards.states() == {"staging": state}


# C: off periods ------------------------------------------------------------


async def test_goals_finished_while_off_are_never_curated(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    provider = ScriptedProvider()
    curator = _curator(store, provider, tmp_path)
    memory = LinkedMemoryStore(store)
    await _stage(store, "off")
    while_off = await _goal_chat(store, "off")
    await _finish(store, while_off)
    await _stage(store, "shadow")
    after = await _goal_chat(store, "after")
    await _finish(store, after)

    await _run(curator)

    assert await memory.run(while_off.id) is None
    assert (await memory.run(after.id)).state == "done"
    assert len(provider.requests) == 1


async def test_changing_between_shadow_and_inject_skips_no_goal(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    memory = LinkedMemoryStore(store)
    goals = []
    for stage in ("inject", "shadow"):
        goals.append(await _goal_chat(store, f"before-{stage}"))
        await _finish(store, goals[-1])
        await _stage(store, stage)

    await _run(_curator(store, ScriptedProvider(), tmp_path))

    assert [(await memory.run(goal.id)).state for goal in goals] == ["done", "done"]


@pytest.mark.parametrize("saved_during", [False, True])
async def test_goals_finished_under_the_kill_switch_are_never_curated(
    tmp_path, monkeypatch, saved_during
):
    store = await _project(tmp_path)
    await _enable(store)
    memory = LinkedMemoryStore(store)
    provider = ScriptedProvider()
    if saved_during:
        await _stage(store, "off")

    monkeypatch.setenv(KILL_SWITCH_ENV, "1")
    killed = _curator(store, provider, tmp_path)
    await killed.startup()
    for state in list(killed._projects.values()):
        await state.task
    if saved_during:
        await _stage(store, "shadow")
    during = await _goal_chat(store, "during")
    await _finish(store, during)
    await _stage(store, "inject")  # not an off-to-on change either way
    await killed.shutdown()

    monkeypatch.delenv(KILL_SWITCH_ENV)
    curator = _curator(store, provider, tmp_path)
    await curator.startup()
    await curator._projects["project"].task
    after = await _goal_chat(store, "after")
    await _finish(store, after)
    await _run(curator)
    await curator.shutdown()

    assert await memory.run(during.id) is None
    assert (await memory.run(after.id)).state == "done"


async def test_off_stops_an_open_run_at_its_chunk_and_on_resumes_it(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    goal = await _goal_chat(store)
    await _finish(store, goal)

    async def turn_off(call):
        if call == 1:
            await _stage(store, "off")

    provider = ScriptedProvider(during=turn_off)
    curator = _curator(store, provider, tmp_path, chunk_messages=1)
    memory = LinkedMemoryStore(store)
    await _run(curator)
    run = await memory.run(goal.id)
    assert (run.state, run.reason, len(provider.requests)) == (
        "paused",
        "linked memory is off",
        1,
    )

    await _stage(store, "shadow")
    await _run(curator)
    assert (await memory.run(goal.id)).state == "done"
    assert len(provider.requests) == 2  # the second message only
    assert "[e1] agent:" in provider.prompts[1]


async def test_a_goal_finished_while_off_gets_no_run_from_a_waiting_loop(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    first = await _goal_chat(store)
    await _finish(store, first)
    curator = _curator(store, ScriptedProvider(), tmp_path, quiet_seconds=3600)
    curator.config = curator.config.__class__(quiet_seconds=3600, poll_seconds=30)
    curator._last_live = float("inf")
    memory = LinkedMemoryStore(store)
    curator.wake("project")
    for _ in range(500):
        run = await memory.run(first.id)
        if run is not None and run.state == "paused":
            break
        await asyncio.sleep(0.01)
    assert run.reason == "quiet_period"

    await _stage(store, "off")
    second = await _goal_chat(store, "second")
    await _finish(store, second)
    await _run(curator)
    assert await memory.run(second.id) is None


async def test_a_project_worker_applies_the_kill_switch_and_restarts_the_cursor(
    execution, monkeypatch, tmp_path
):
    _, runtime, _, lease = execution
    memory = LinkedMemoryStore(runtime)
    with execution_context(lease):
        saved = await memory.write_settings(
            "mine", LinkedMemoryWrite(stage="shadow", expected_revision=0), actor="t"
        )
        assert await memory.cursor("mine") is not None
        monkeypatch.setenv(KILL_SWITCH_ENV, "1")
        curator = _curator(runtime, ScriptedProvider(), tmp_path)
        await curator._run_project("mine")
        assert await memory.cursor("mine") is None
        monkeypatch.delenv(KILL_SWITCH_ENV)
        for stage in ("off", "shadow"):
            saved = await memory.write_settings(
                "mine",
                LinkedMemoryWrite(stage=stage, expected_revision=saved.revision),
                actor="t",
            )
        assert await memory.cursor("mine") is not None
        # The worker's project fence accepts the other new statements too.
        cards = Cards(runtime, "mine")
        await cards.commit(_card("n1", "staging"))
        await cards.commit(_card("n2", "production"), "staging")
        await cards.commit(_card("n3", "staging"), "production")
        assert await cards.states() == {"staging": "active", "production": "superseded"}
        run = await memory.set_run_state(cards.run, "done")
        await memory.resume_run(run, ["session"], {"session": 0, "after": 3})
        status = await memory.status("mine")
        assert (status["backlog"], status["spend"]["input_tokens"]) == (1, 0)


# D: a goal completed again ----------------------------------------------------


async def _with_child(store, goal):
    await store.create(
        ChatSession(
            id="child",
            engagement_id="project",
            title="Child",
            provider_profile_id="local",
            model="local-model",
        )
    )
    await _say(store, "child", 1, "The child found the export route.")
    return await store.update(
        ChatGoal,
        goal.id,
        {"child_session_ids": ["child"]},
        expected_revision=goal.revision,
    )


@pytest.mark.parametrize("position", ["current", "saved-before-this-release"])
async def test_a_reopened_goal_is_curated_from_each_chats_last_message(
    tmp_path, position
):
    store = await _project(tmp_path)
    await _enable(store)
    goal = await _with_child(store, await _goal_chat(store))
    await _finish(store, goal)
    provider = ScriptedProvider()
    curator = _curator(store, provider, tmp_path)
    memory = LinkedMemoryStore(store)
    await _run(curator)
    run = await memory.run(goal.id)
    assert (run.state, len(provider.requests)) == ("done", 2)
    if position != "current":
        old = {key: run.position[key] for key in ("session", "after")}
        async with memory.database.session() as session:
            await session.execute(update(LinkedMemoryGoalRunRow).values(position=old))

    await _reopen(store, goal)
    await _say(store, "session", 3, "The limit is ten attempts, not five.")
    await _say(store, "child", 2, "The export route needs a token.")
    await _finish(store, await store.get(ChatGoal, goal.id))
    await _run(curator)

    assert (await memory.run(goal.id)).state == "done"
    again = provider.prompts[2:]
    assert len(again) == 2
    assert "ten attempts, not five" in again[0] and "rate-limits" not in again[0]
    assert "needs a token" in again[1] and "found the export" not in again[1]
    # A replayed completion reads nothing twice.
    await curator._start_run("project", {"goal_id": goal.id})
    await _run(curator)
    assert len(provider.requests) == 4


async def test_a_goal_reopened_during_its_run_waits_for_its_next_completion(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    goal = await _goal_chat(store)
    await _finish(store, goal)

    async def reopen(call):
        if call == 1:
            await _reopen(store, goal)

    provider = ScriptedProvider(during=reopen)
    curator = _curator(store, provider, tmp_path, chunk_messages=1)
    memory = LinkedMemoryStore(store)
    await _run(curator)
    run = await memory.run(goal.id)
    assert (run.state, run.reason, len(provider.requests)) == (
        "done",
        "goal reopened",
        1,
    )
    await _finish(store, await store.get(ChatGoal, goal.id))
    await _run(curator)
    assert len(provider.requests) == 2 and "[e1] agent:" in provider.prompts[1]


# Wakes, deletions, prompt room, status --------------------------------------


async def test_a_goal_completed_as_the_loop_ends_is_curated(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    curator = _curator(store, ScriptedProvider(), tmp_path)
    store.on_project_oversight_change(curator.notify)
    goal = await _goal_chat(store)
    await asyncio.sleep(0)
    real = curator.memory.open_runs
    finished = []

    async def open_runs(project_id):
        rows = await real(project_id)
        if not finished:
            finished.append(await _finish(store, goal))
            await asyncio.sleep(0.05)  # the event's wake reaches the loop
        return rows

    curator.memory.open_runs = open_runs
    await _run(curator)
    run = await LinkedMemoryStore(store).run(goal.id)
    assert run is not None and run.state == "done"


async def test_deleting_a_chat_during_its_call_lets_the_next_goal_run(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    goals = [await _goal_chat(store), await _goal_chat(store, "second")]
    for goal in goals:
        await _finish(store, goal)

    async def delete(call):
        if call == 1:
            await store.delete_chat_session("session")

    provider = ScriptedProvider(during=delete)
    await _run(_curator(store, provider, tmp_path))
    memory = LinkedMemoryStore(store)
    assert await memory.run(goals[0].id) is None
    assert (await memory.run(goals[1].id)).state == "done"
    assert len(provider.requests) == 2


async def test_every_message_is_shown_before_the_position_passes_it(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    goal = await _goal_chat(store)
    for sequence in range(3, 21):
        await _say(store, "session", sequence, f"finding-{sequence} " + "word " * 300)
    await _finish(store, goal)
    provider = ScriptedProvider()
    await _run(_curator(store, provider, tmp_path, max_chunk_chars=6_000))
    text = "\n".join(provider.prompts)
    missing = [n for n in range(3, 21) if f"finding-{n} " not in text]
    assert missing == []


def test_an_oversized_message_keeps_its_own_text_and_holds_back_later_ones():
    steps = [
        {"sequence": 1, "role": "tool", "tool_name": "command", "text": "x" * 900}
        for _ in range(100)
    ]
    entries = [
        *steps,
        {"sequence": 1, "role": "agent", "text": "The final answer."},
        {"sequence": 2, "role": "operator", "text": "Next question."},
    ]
    prompt = build_prompt({"entries": entries}, [], budget_chars=6_000)
    assert "[e101] agent: The final answer." in prompt["content"]
    assert "Next question." not in prompt["content"]
    assert (prompt["through"], prompt["refs"]["e101"]) == (1, 100)
    assert len(prompt["content"]) <= 6_000

    huge = [{**steps[0], "text": "я" * 900}] * 3_000
    fitted = fit_chunk({"entries": [*huge, *entries[-2:]]}, [])["entries"]
    assert fitted[-1]["text"] == "The final answer." and len(fitted) < 3_000


async def test_status_counts_every_run_and_only_open_errors(tmp_path):
    store = await _project(tmp_path)
    memory = LinkedMemoryStore(store)
    for number in range(205):
        run = await memory.create_run("project", f"goal-{number}", ["session"])
        if number >= 5:
            await memory.commit_chunk(
                run,
                cards=[],
                links=[],
                position={"session": 0, "after": 1},
                usage={"input_tokens": 10, "output_tokens": 2, "cost_usd": 0.5},
                model="model",
                final_state="done",
            )
    status = await memory.status("project")
    assert (status["backlog"], len(status["runs"])) == (5, 20)
    assert status["spend"] == {
        "input_tokens": 2_000,
        "output_tokens": 400,
        "cost_usd": 100.0,
    }

    run = await memory.set_run_state(
        await memory.run("goal-0"), "paused", last_error="ProviderOverloadedError"
    )
    assert (await memory.status("project"))["last_error"] == "ProviderOverloadedError"
    await memory.set_run_state(run, "done")
    assert (await memory.status("project"))["last_error"] is None


async def test_a_recovered_call_clears_the_runs_error(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    goal = await _goal_chat(store)
    await _finish(store, goal)
    provider = ScriptedProvider()
    provider.fail = ProviderOverloadedError("busy", status_code=429, retry_after=None)
    curator = _curator(store, provider, tmp_path, rate_limit_cooldown=0)
    memory = LinkedMemoryStore(store)
    seen = []
    real = curator._set_state

    async def set_state(run, value, **fields):
        run = await real(run, value, **fields)
        if fields.get("last_error"):
            seen.append(run.last_error)
            provider.fail = None
        return run

    curator._set_state = set_state
    await _run(curator)
    run = await memory.run(goal.id)
    assert seen == ["ProviderOverloadedError"]
    assert (run.state, run.last_error) == ("done", None)
