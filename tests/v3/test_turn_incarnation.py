"""Turns record the project worker incarnation that created them."""

import pytest

from nebula.v3.domain import ChatTurn, HarnessTurn
from nebula.v3.execution_scope import execution_context
from nebula.v3.runtime_coordination import ProjectLease
from nebula.v3.turn_incarnation import (
    created_by_current_owner,
    created_by_earlier_owner,
)
from tests.v3.test_harnesses import _runtime

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_turns_record_the_worker_incarnation_that_created_them(tmp_path):
    store, engagement, profile, _, _, runtime = await _runtime(tmp_path)
    try:
        lease = ProjectLease(engagement.id, "runtime-current", 7)

        async def prepare(chat_session_id=None):
            return await runtime.prepare_chat(
                engagement_id=engagement.id,
                profile_id=profile.id,
                model=None,
                prompt="hello",
                chat_session_id=chat_session_id,
                harness_session_id=None,
                mcp_server_ids=None,
            )

        with execution_context(lease):
            chat, chat_turn, harness_turn = await prepare()
        for saved in (
            await store.get(ChatTurn, chat_turn.id),
            await store.get(HarnessTurn, harness_turn.id),
        ):
            assert (saved.created_runtime_id, saved.created_fencing_token) == (
                "runtime-current",
                7,
            )
            assert created_by_current_owner(saved, lease)
            assert not created_by_earlier_owner(saved, lease)
            # The next owner of the project holds a higher fencing token.
            successor = ProjectLease(engagement.id, "runtime-next", 8)
            assert created_by_earlier_owner(saved, successor)
            assert not created_by_current_owner(saved, successor)

        # Outside a worker nothing is stamped, and such a turn counts as
        # earlier, as every turn did before the stamp existed.
        await runtime.cancel_turn(harness_turn.id, reason="Settle the fixture")
        _chat, _turn, unstamped = await prepare(chat.id)
        saved = await store.get(HarnessTurn, unstamped.id)
        assert saved.created_runtime_id is None
        assert created_by_earlier_owner(saved, lease)
        assert created_by_earlier_owner(saved, None)
    finally:
        await runtime.shutdown()
        await store.event_history.close()
        await store.database.dispose()
