"""Approval delivery contracts; disposable Core, no commands or vendor calls."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio

import httpx
import pytest

from nebula.v3.api import create_app
from nebula.v3.domain import Approval, ChatSession, ChatTurn, HarnessTurn, ToolCall
from nebula.v3.storage import revise_latest
from tests.v3.test_harnesses import _runtime


async def fixture(tmp_path, tool_name="run_command"):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    session = await runtime.create_session(
        engagement_id=project.id,
        profile_id=profile.id,
        model="test-model",
        mcp_server_ids=[],
    )
    chat = await store.create(
        ChatSession(
            title="Approval fixture",
            engagement_id=project.id,
            backend="harness",
            harness_profile_id=profile.id,
            harness_session_id=session.id,
            model="test-model",
        )
    )
    owner = await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=chat.id,
            backend="harness",
            model="test-model",
            status="waiting_approval",
        )
    )
    turn = await store.create(
        HarnessTurn(
            engagement_id=project.id,
            harness_session_id=session.id,
            chat_session_id=chat.id,
            chat_turn_id=owner.id,
            origin="chat",
            prompt="Read fixture",
            status="waiting_approval",
        )
    )
    call = await store.create(
        ToolCall(
            engagement_id=project.id,
            run_id=owner.id,
            origin="chat",
            chat_turn_id=owner.id,
            tool_name=tool_name,
            risk_class="passive",
            metadata={"harness_turn_id": turn.id},
            status="waiting_approval",
        )
    )
    approval = await store.create(
        Approval(
            engagement_id=project.id,
            run_id=owner.id,
            origin="chat",
            chat_session_id=chat.id,
            chat_turn_id=owner.id,
            tool_call_id=call.id,
            risk_class="passive",
            policy_rationale="Fixture confirmation",
            requested_by="test",
            exact_request={
                "tool_name": tool_name,
                "arguments": {"path": "fixture.txt"},
            },
        )
    )
    (
        await store.update(
            ChatTurn,
            owner.id,
            {"approval_id": approval.id, "harness_turn_id": turn.id},
            expected_revision=owner.revision,
        )
    )
    app = create_app(store, auth_token="fixture", harness_runtime_service=runtime)
    return app, store, runtime, approval, turn, owner


@pytest.mark.parametrize("tool_name", ["run_command", "read_file"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_decision_delivers_to_exact_waiter_and_retry_does_not_redeliver(
    tmp_path, tool_name, decision
):
    async def scenario():
        app, store, runtime, approval, turn, _ = await fixture(tmp_path, tool_name)
        waiter = asyncio.get_running_loop().create_future()
        unrelated = asyncio.get_running_loop().create_future()
        runtime._approval_futures[approval.id] = waiter
        runtime._approval_futures["unrelated"] = unrelated
        runtime._broker_approval_ids.add(approval.id)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer fixture"},
        ) as client:
            url = f"/api/v1/approvals/{approval.id}/decision"
            response = await client.post(url, json={"decision": decision})
            assert response.status_code == 200, response.text
            assert waiter.done(), "Recorded decision never reached the harness waiter"
            assert waiter.result().allowed == (decision == "approve")
            assert not unrelated.done()
            assert response.json()["continuation"]["status"] == "delivered"
            assert response.json()["continuation"]["harness_turn_id"] == turn.id
            revision = (await store.get(Approval, approval.id)).revision
            retry = await client.post(url, json={"decision": decision})
            assert retry.status_code == 200
            assert retry.json() == response.json()
            assert (await store.get(Approval, approval.id)).revision == revision
            conflict = await client.post(
                url, json={"decision": "reject" if decision == "approve" else "approve"}
            )
            assert conflict.status_code == 409
            assert (
                conflict.json()["detail"]["approval"]["status"]
                == response.json()["status"]
            )

    (await scenario())


async def test_missing_waiter_preserves_decision_and_interrupts_instead_of_replaying(
    tmp_path,
):
    async def scenario():
        app, store, _, approval, turn, owner = await fixture(tmp_path)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer fixture"},
        ) as client:
            response = await client.post(
                f"/api/v1/approvals/{approval.id}/decision",
                json={"decision": "approve"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "approved"
            assert response.json()["continuation"]["status"] == "failed"
            assert (await store.get(HarnessTurn, turn.id)).status.value == "interrupted"
            assert (await store.get(ChatTurn, owner.id)).status.value == "interrupted"

    (await scenario())


async def test_cancelled_waiter_does_not_resurrect_terminal_turn(tmp_path):
    async def scenario():
        _, store, runtime, approval, turn, owner = await fixture(tmp_path)
        task = asyncio.create_task(runtime._wait_for_broker_approval(turn, approval))
        await asyncio.sleep(0)
        # The waiter is still saving its bookkeeping on the turn, so end both
        # records on their newest revision, as Stop does.
        for model, entity_id in ((HarnessTurn, turn.id), (ChatTurn, owner.id)):
            await revise_latest(
                store, model, entity_id, lambda _latest: {"status": "cancelled"}
            )
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert (await store.get(HarnessTurn, turn.id)).status.value == "cancelled"
        assert (await store.get(ChatTurn, owner.id)).status.value == "cancelled"

    (await scenario())


async def test_restart_reconciles_recorded_but_undelivered_decision(tmp_path):
    async def scenario():
        _, store, runtime, approval, turn, owner = await fixture(tmp_path)
        (
            await store.update(
                Approval,
                approval.id,
                {
                    "status": "approved",
                    "continuation": {
                        "harness_turn_id": turn.id,
                        "status": "pending",
                    },
                },
                expected_revision=approval.revision,
            )
        )
        await runtime.startup()
        assert (await store.get(Approval, approval.id)).status.value == "approved"
        assert (await store.get(Approval, approval.id)).continuation.status == "failed"
        assert (await store.get(HarnessTurn, turn.id)).status.value == "interrupted"
        assert (await store.get(ChatTurn, owner.id)).status.value == "interrupted"
        assert not runtime._approval_futures

    (await scenario())


async def test_resolving_one_request_keeps_the_other_pending(tmp_path):
    async def scenario():
        _, store, runtime, approval, turn, owner = await fixture(tmp_path)
        second = await store.create(
            approval.model_copy(update={"id": "second-request"})
        )
        first_task = asyncio.create_task(
            runtime._wait_for_broker_approval(turn, approval)
        )
        second_task = asyncio.create_task(
            runtime._wait_for_broker_approval(turn, second)
        )
        await asyncio.sleep(0)
        decided = await store.update(
            Approval,
            approval.id,
            {"status": "approved"},
            expected_revision=approval.revision,
        )
        await runtime.resolve_approval(decided)
        await first_task
        # The owner moves on to the other request in the waiter's callback.
        async with asyncio.timeout(30):
            while (await store.get(ChatTurn, owner.id)).approval_id != second.id:
                await asyncio.sleep(0.01)
        assert (
            await store.get(HarnessTurn, turn.id)
        ).status.value == "waiting_approval"
        assert not second_task.done()
        second_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second_task

    (await scenario())


async def test_decision_while_the_waiter_links_its_call_reaches_the_waiter(
    tmp_path, monkeypatch
):
    """The card is visible before the waiter has saved anything on the turn."""

    app, store, runtime, approval, turn, _ = await fixture(tmp_path)
    linking, release = asyncio.Event(), asyncio.Event()
    attach = runtime._attach_gateway_tool_call

    async def held_attach(*args):
        linking.set()
        await release.wait()
        return await attach(*args)

    monkeypatch.setattr(runtime, "_attach_gateway_tool_call", held_attach)
    waiter = asyncio.create_task(runtime._wait_for_broker_approval(turn, approval))
    async with asyncio.timeout(30):
        await linking.wait()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer fixture"},
        ) as client:
            response = await client.post(
                f"/api/v1/approvals/{approval.id}/decision",
                json={"decision": "approve"},
            )
        release.set()
        assert response.status_code == 200, response.text
        assert response.json()["continuation"]["status"] == "delivered"
        assert (await waiter).allowed is True
    assert (await store.get(HarnessTurn, turn.id)).status.value != "interrupted"


async def test_activity_write_failure_reconciles_waiter_without_execution(
    tmp_path, monkeypatch
):
    async def scenario():
        _, store, runtime, approval, turn, owner = await fixture(tmp_path)
        waiter = asyncio.get_running_loop().create_future()
        runtime._approval_futures[approval.id] = waiter
        runtime._broker_approval_ids.add(approval.id)
        decided = await store.update(
            Approval,
            approval.id,
            {
                "status": "approved",
                "continuation": {"harness_turn_id": turn.id, "status": "pending"},
            },
            expected_revision=approval.revision,
        )

        def unavailable(*args, **kwargs):
            raise RuntimeError("injected activity write failure")

        monkeypatch.setattr(runtime, "_persist_activity", unavailable)
        with pytest.raises(RuntimeError, match="injected activity"):
            await runtime.resolve_approval(decided)
        assert waiter.cancelled(), (
            "An undeliverable decision must not leave an orphan waiter"
        )
        assert approval.id not in runtime._approval_futures
        assert (await store.get(Approval, approval.id)).continuation.status == "failed"
        assert (await store.get(HarnessTurn, turn.id)).status.value == "interrupted"
        assert (await store.get(ChatTurn, owner.id)).status.value == "interrupted"

    (await scenario())


@pytest.mark.parametrize("missing", ["call", "turn"])
async def test_restart_survives_a_removed_delivery_owner_without_replay(
    tmp_path, missing
):
    async def scenario():
        _, store, runtime, approval, turn, _ = await fixture(tmp_path)
        (
            await store.update(
                Approval,
                approval.id,
                {
                    "status": "approved",
                    "continuation": {"harness_turn_id": turn.id, "status": "pending"},
                },
                expected_revision=approval.revision,
            )
        )
        (
            await store.delete(
                ToolCall if missing == "call" else HarnessTurn,
                approval.tool_call_id if missing == "call" else turn.id,
            )
        )
        await runtime.startup()
        saved = await store.get(Approval, approval.id)
        assert saved.status.value == "approved"
        assert saved.continuation.status == "failed"
        assert saved.continuation.harness_turn_id == turn.id
        assert not runtime._approval_futures
        assert not runtime._connections

    (await scenario())


pytestmark = pytest.mark.anyio
