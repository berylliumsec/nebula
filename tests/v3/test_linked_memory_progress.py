"""No model answer, link or message size keeps a project's curation in place."""

import asyncio
import json

import pytest

from nebula.v3.domain import ChatGoal, ChatGoalStatus, ChatSession, utc_now
from nebula.v3.execution_scope import execution_context
from nebula.v3.linked_memory import LinkedMemoryStore
from nebula.v3.linked_memory_helper import (
    CurationHelper,
    HelperRequestRejected,
    HelperState,
    HelperUnavailable,
    handle,
)
from tests.v3.async_test_support import (
    close_database_handles as close_database_handles,
)
from tests.v3.test_execution_scope import (
    anyio_backend as anyio_backend,
    execution as execution,
)
from tests.v3.test_linked_memory import (
    CurationProvider,
    InProcessHelper,
    _curator,
    _enable,
    _finish,
    _goal_chat,
    _project,
)
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

QUOTE = "production is out of scope"


def _answer(*, ref="e1", **card):
    return json.dumps(
        {
            "cards": [
                {
                    "kind": "fact",
                    "title": "Staging only",
                    "summary": "Every test uses the staging API.",
                    "evidence": {"ref": ref, "quote": QUOTE},
                    **card,
                }
            ]
        }
    )


class ReplyingHelper(InProcessHelper):
    """Reports a failed request the way the real client does."""

    def __init__(self, verify_error: Exception | None = None):
        super().__init__()
        self.verify_error = verify_error

    async def call(self, op, payload):
        if op == "verify" and self.verify_error is not None:
            raise self.verify_error
        try:
            return await super().call(op, payload)
        except Exception as error:
            raise HelperUnavailable(type(error).__name__) from error


async def _curate_once(store, tmp_path, provider, helper, **config):
    curator = _curator(store, provider, tmp_path, **config)
    curator.helper = helper
    task = asyncio.create_task(curator._run_project("project"))
    try:
        await asyncio.wait_for(asyncio.shield(task), 5)
    except TimeoutError:
        pass
    finally:
        curator._loop = None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("answer", "cards", "reason"),
    [
        (_answer(ref=["e1", "e2"]), 1, None),
        (_answer(ref={"entry": "e1"}), 1, None),
        (_answer(title="Staging \ud800 only"), 1, None),
        ('{"cards": 5}', 0, "model output had no list of cards"),
        ("[" * 100_000, 0, "model output was not JSON"),
    ],
    ids=["list-ref", "object-ref", "half-surrogate", "cards-number", "deep-nesting"],
)
async def test_malformed_answer_is_paid_once_and_settles_its_chunk(
    tmp_path, answer, cards, reason
):
    store = await _project(tmp_path)
    await _enable(store)
    goal = await _goal_chat(store)
    await _finish(store, goal)
    provider = CurationProvider(answer)
    settled = []
    real = LinkedMemoryStore.commit_chunk

    async def commit(self, run, **kwargs):
        settled.append(kwargs["reason"])
        return await real(self, run, **kwargs)

    helper = ReplyingHelper()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(LinkedMemoryStore, "commit_chunk", commit)
        await _curate_once(store, tmp_path, provider, helper)

    memory = LinkedMemoryStore(store)
    run = await memory.run(goal.id)
    assert (run.state, len(provider.requests), run.input_tokens) == ("done", 1, 120)
    assert settled == [reason]
    assert len(await memory.cards("project")) == cards


async def test_unverifiable_answer_is_settled_and_a_lost_one_counts_to_the_cap(
    tmp_path,
):
    store = await _project(tmp_path)
    await _enable(store)
    memory = LinkedMemoryStore(store)
    rejected = await _goal_chat(store)
    await _finish(store, rejected)
    provider = CurationProvider(_answer())
    await _curate_once(
        store,
        tmp_path,
        provider,
        ReplyingHelper(HelperRequestRejected("helper error: MemoryError")),
    )
    run = await memory.run(rejected.id)
    assert (run.state, len(provider.requests), run.input_tokens) == ("done", 1, 120)

    # The helper dies during verification: the chunk runs again, but each paid
    # call counts, so the goal's own spend cap ends it.
    lost = await _goal_chat(store, "second")
    await _finish(store, lost)
    provider = CurationProvider(_answer())
    await _curate_once(
        store,
        tmp_path,
        provider,
        ReplyingHelper(HelperUnavailable("helper exited")),
        max_tokens_per_goal=320,
    )
    run = await memory.run(lost.id)
    assert (run.state, len(provider.requests)) == ("capped", 2)
    assert run.input_tokens + run.output_tokens == 320


async def test_goal_with_an_oversized_answer_lets_later_goals_run(tmp_path):
    store = await _project(tmp_path)
    await _enable(store)
    goals = [await _goal_chat(store), await _goal_chat(store, "second")]
    for goal in goals:
        await _finish(store, goal)
    provider = CurationProvider(_answer())
    helper = CurationHelper()
    curator = _curator(store, provider, tmp_path)
    curator.helper = helper
    real = curator._session_entries

    async def entries(session):
        found = await real(session)
        if session.id != "session":
            return found
        step = {
            "sequence": 2,
            "role": "tool",
            "tool_name": "command",
            "denied": False,
            "text": "я" * 4_000,
            "ref": {"session_id": session.id},
        }
        return [found[0], *([step] * 3_000), found[1]]

    curator._session_entries = entries
    task = asyncio.create_task(curator._run_project("project"))
    try:
        await asyncio.wait([task], timeout=20)
    finally:
        curator._loop = None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await helper.stop()
    memory = LinkedMemoryStore(store)
    runs = [await memory.run(goal.id) for goal in goals]
    assert [run and run.state for run in runs] == ["done", "done"]
    # The oversized answer gets its own prompt after the message before it.
    assert [run.input_tokens for run in runs] == [240, 120]


async def test_repeated_links_commit_once_in_a_worker(execution):
    control, runtime, _, lease = execution
    await control.create(
        ChatSession(
            id="chat",
            engagement_id="mine",
            title="Goal chat",
            provider_profile_id="provider",
            model="model",
        )
    )
    goal = await control.create(
        ChatGoal(
            engagement_id="mine",
            session_id="chat",
            objective="Map the login flow",
            completion_criteria=["Done"],
            status=ChatGoalStatus.RUNNING,
            started_at=utc_now(),
        )
    )
    state = HelperState()
    state.embedding_state = "lexical"

    def verified(role, answer, candidates=()):
        return handle(
            state,
            {
                "op": "verify",
                "chunk": {"entries": [{"role": role, "text": QUOTE, "ref": {}}]},
                "prompt": {
                    "refs": {"e1": 0},
                    "candidates": {
                        f"k{index}": card["id"]
                        for index, card in enumerate(candidates, start=1)
                    },
                },
                "candidates": list(candidates),
                "text": answer,
            },
        )

    memory = LinkedMemoryStore(runtime)
    with execution_context(lease):
        run = await memory.create_run("mine", goal.id, ["chat"])

        async def commit(run, result, after):
            return await memory.commit_chunk(
                run,
                cards=result["cards"],
                links=result["links"],
                position={"session": 0, "after": after},
                usage={"input_tokens": 10},
                model="model",
            )

        run, counts = await commit(
            run, verified("operator", _answer(title="Staging only")), 1
        )
        assert counts["cards"] == 1
        old = [card.candidate() for card in await memory.candidate_cards("mine", 10)]
        # An agent may not supersede the operator: the first link is weakened
        # to a proposed contradiction, beside the one it states outright.
        links = [
            {"to": "k1", "type": kind, "reason": kind}
            for kind in ("supersedes", "contradicts", "updates", "updates")
        ]
        result = verified(
            "agent",
            _answer(
                title="Production is allowed", summary="Another claim.", links=links
            ),
            old,
        )
        assert len(result["links"]) == 4
        run, counts = await commit(run, result, 2)
        assert (counts["cards"], counts["links"]) == (1, 2)
        assert (run.position["after"], run.input_tokens) == (2, 20)
        status = await memory.status("mine")
        assert (status["links"]["accepted"], status["links"]["proposed"]) == (2, 0)
