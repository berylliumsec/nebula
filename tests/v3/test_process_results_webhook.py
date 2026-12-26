from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import hashlib
import ipaddress
import json
import sqlite3
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3 import automation_runtime as automation_runtime_module
from nebula.v3.api import create_app
from nebula.v3.automation_runtime import (
    MAX_RESULTS_OUTPUT_BYTES,
    ProcessIORequest,
    ProcessResultsRequest,
    RunCommandRequest,
)
from nebula.v3.automation_tools import (
    AutomationBroker,
    AutomationToolComponents,
    AutomationToolPlatform,
)
from nebula.v3.chat import (
    ChatCompletionRequest,
    ChatRequestMessage,
    ChatService,
    PausedRuntimeChanged,
    PreparedChat,
)
from nebula.v3.chat_turn_ledger import ChatTurnLedger
from nebula.v3.database import ChatTurnStepEventRow, ProviderTurnQueueRow
from nebula.v3.domain import (
    Approval,
    ApprovalStatus,
    AutomationApprovalPolicy,
    AutomationNetworkMode,
    ChatGoal,
    ChatGoalStatus,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatSubagent,
    ChatSubagentStatus,
    ChatTurn,
    ChatTurnStatus,
    CommandExecution,
    CommandExecutionStatus,
    Engagement,
    RiskClass,
    ProviderProfile,
    ScopePolicy,
    ToolCall as DurableToolCall,
    ToolCallOrigin,
    ToolCallStatus,
    utc_now,
)
from nebula.v3.providers import ModelMessage, ModelRequest, ModelResponse, ToolCall
from nebula.v3.storage import ConflictError, NebulaStore, revise_latest
from nebula.v3.tool_results import (
    MAX_EXCERPT_BYTES,
    ToolArtifactRef,
    ToolOutputService,
    ToolResultReceipt,
    compact_model_receipt,
    sanitize_model_history_result,
    serialize_model_result,
)
from tests.v3.test_automation_runtime import runtime
from tests.v3.test_chat import FakeProvider
from tests.v3.test_chat_tool_loop import ScriptedProvider, _response


async def test_background_command_issues_lan_results_url_and_api_key(tmp_path):
    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        manager.callback_origin = "http://192.168.1.20:8000"
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="session-1",
            request=RunCommandRequest(
                command="wait-forever",
                background=True,
                network=AutomationNetworkMode.PROJECT_SCOPE,
            ),
            tool_call_id="tool-1",
            chat_session_id="session-1",
            chat_turn_id="turn-1",
        )
        assert started.results_url == (
            f"http://192.168.1.20:8000/api/v1/automation-processes/{started.process_id}/results"
        )
        assert started.results_api_key
        app = create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            automation_runtime=manager,
        )
        client = TestClient(app)
        denied = await client.post(
            f"/api/v1/automation-processes/{started.process_id}/results",
            json={"status": "complete", "summary": "done"},
        )
        assert denied.status_code == 401
        wrong = await client.post(
            f"/api/v1/automation-processes/{started.process_id}/results",
            headers={"Authorization": "Bearer not-the-key"},
            json={"status": "complete", "summary": "done"},
        )
        assert wrong.status_code == 401
        accepted = await client.post(
            f"/api/v1/automation-processes/{started.process_id}/results",
            headers={"X-Nebula-Api-Key": started.results_api_key},
            json={"status": "complete", "summary": "scan finished", "exit_code": 0},
        )
        assert accepted.status_code == 200, accepted.text
        # A small acknowledgement, not the process record: a command that
        # prints the response keeps only this in its own stdout.
        assert accepted.json() == {
            "accepted": True,
            "process_id": started.process_id,
            "status": "completed",
            "exit_code": 0,
        }
        replay = await client.post(
            f"/api/v1/automation-processes/{started.process_id}/results",
            headers={"X-Nebula-Api-Key": started.results_api_key},
            json={"status": "complete", "summary": "scan finished", "exit_code": 0},
        )
        assert replay.status_code == 200, replay.text
        changed = await client.post(
            f"/api/v1/automation-processes/{started.process_id}/results",
            headers={"X-Nebula-Api-Key": started.results_api_key},
            json={"status": "complete", "summary": "again"},
        )
        assert changed.status_code == 409

    (await scenario())


async def test_results_webhook_resumes_waiting_provider_turn(tmp_path):
    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        manager.callback_origin = "http://10.0.0.8:8765"
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        profile = await store.create(
            ProviderProfile(
                id="provider",
                name="Local",
                provider_type="vllm",
                is_local=True,
                model_allowlist=["model-a"],
                metadata={"default_model": "model-a"},
            )
        )
        chat = ChatService(
            store,
            provider_factory=lambda _: FakeProvider(profile.id, local=True),
            workspace_resolver=lambda _: tmp_path / "workspaces" / engagement.id,
        )
        session = await store.create(
            ChatSession(
                id="session-callback",
                engagement_id=engagement.id,
                title="Callback",
                provider_profile_id=profile.id,
                model="model-a",
            )
        )
        turn = await store.create(
            ChatTurn(
                id="turn-callback",
                engagement_id=engagement.id,
                session_id=session.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.WAITING_CALLBACK,
                request_snapshot={
                    "model_request": {"model": "model-a", "messages": []}
                },
            )
        )
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id=session.id,
            request=RunCommandRequest(command="wait-forever", background=True),
            tool_call_id="tool-scan",
            chat_session_id=session.id,
            chat_turn_id=turn.id,
        )
        (
            await store.update(
                ChatTurn,
                turn.id,
                {
                    "status": ChatTurnStatus.WAITING_CALLBACK,
                    "tool_history": [
                        {
                            "step": 0,
                            "model_call_id": "call-1",
                            "tool_call_id": "tool-scan",
                            "name": "run_command",
                            "status": "waiting_callback",
                            "process_id": started.process_id,
                            "results_url": started.results_url,
                            "arguments": {
                                "command": "wait-forever",
                                "background": True,
                            },
                        }
                    ],
                },
                expected_revision=turn.revision,
            )
        )
        waiting = await store.get(ChatTurn, turn.id)
        (
            await manager.accept_results(
                started.process_id,
                started.results_api_key or "",
                ProcessResultsRequest(status="complete", summary="ports enumerated"),
            )
        )
        prepared = type("Prepared", (), {})()
        prepared.turn = waiting
        events = []
        async for item in chat._resume_callback_result(prepared, waiting):
            events.append(item)
        assert events[0][0] == "tool_completed"
        assert events[0][1]["status"] == "complete"
        latest = await store.get(ChatTurn, waiting.id)
        assert latest.status == ChatTurnStatus.ROUTING
        assert latest.tool_history[-1]["status"] == "complete"
        await chat.shutdown()

    (await scenario())


async def test_terminal_background_process_without_callback_becomes_unknown_failure(
    tmp_path,
):
    """A dead callback producer must not leave its tool and turn looking live."""

    async def scenario():
        manager, store, artifacts, engagement, sessions = await runtime(tmp_path)
        manager.callback_origin = "http://10.0.0.8:8765"
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        profile = await store.create(
            ProviderProfile(
                id="provider-missing-callback",
                name="Local",
                provider_type="vllm",
                is_local=True,
                model_allowlist=["model-a"],
                metadata={"default_model": "model-a"},
            )
        )
        chat = ChatService(
            store,
            artifact_store=manager.artifact_store,
            provider_factory=lambda _: FakeProvider(profile.id, local=True),
            workspace_resolver=lambda _: tmp_path / "workspaces" / engagement.id,
        )
        session = await store.create(
            ChatSession(
                id="session-missing-callback",
                engagement_id=engagement.id,
                title="Missing callback",
                provider_profile_id=profile.id,
                model="model-a",
            )
        )
        turn = await store.create(
            ChatTurn(
                id="turn-missing-callback",
                engagement_id=engagement.id,
                session_id=session.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.WAITING_CALLBACK,
                request_snapshot={
                    "model_request": {"model": "model-a", "messages": []}
                },
            )
        )
        call = await store.create(
            DurableToolCall(
                id="tool-missing-callback",
                engagement_id=engagement.id,
                run_id=turn.id,
                origin=ToolCallOrigin.CHAT,
                chat_session_id=session.id,
                chat_turn_id=turn.id,
                tool_name="run_command",
                status=ToolCallStatus.RUNNING,
                risk_class=RiskClass.NETWORK_ACTION,
                arguments={"command": "wait-forever", "background": True},
                started_at=utc_now(),
            )
        )
        notified: list[str] = []
        manager.bind_process_terminal_observer(notified.append)
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id=session.id,
            request=RunCommandRequest(command="wait-forever", background=True),
            tool_call_id=call.id,
            chat_session_id=session.id,
            chat_turn_id=turn.id,
        )
        turn = await store.update(
            ChatTurn,
            turn.id,
            {
                "tool_history": [
                    {
                        "step": 0,
                        "model_call_id": "call-1",
                        "tool_call_id": call.id,
                        "name": "run_command",
                        "status": "waiting_callback",
                        "process_id": started.process_id,
                        "results_url": started.results_url,
                        "arguments": {
                            "command": "wait-forever",
                            "background": True,
                        },
                    }
                ]
            },
            expected_revision=turn.revision,
        )

        await sessions[0].processes[0].terminate()
        managed = manager._processes[started.process_id]
        assert managed.final_task is not None
        execution = await managed.final_task
        assert execution.status.value == "failed"
        assert execution.metadata.get("results_received") is not True
        assert notified == [started.process_id]

        resumed: list[str] = []

        async def prepare_resume(turn_id: str) -> str:
            return turn_id

        async def start_provider_turn(prepared: str, **_kwargs: object) -> str:
            resumed.append(prepared)
            return prepared

        chat.prepare_resume = prepare_resume  # type: ignore[method-assign,assignment]
        chat.start_provider_turn = start_provider_turn  # type: ignore[method-assign,assignment]
        assert (await chat.reconcile_waiting_callbacks()) == [turn.id]
        assert resumed == [turn.id]
        latest = await store.get(ChatTurn, turn.id)
        receipt = json.loads(latest.tool_history[-1]["provider_result"])
        assert receipt["schema"] == "nebula.tool-failure/v1"
        assert receipt["category"] == "missing_callback"
        assert receipt["side_effects"] == "unknown"
        assert receipt["retry_safe"] is False
        assert latest.status == ChatTurnStatus.ROUTING
        assert latest.tool_history[-1]["status"] == "failed"
        durable_call = await store.get(DurableToolCall, call.id)
        assert durable_call.status == ToolCallStatus.FAILED
        assert durable_call.result == receipt

        # A competing wake may have settled the turn before startup recovery
        # revisits the old callback step. The durable tool row must still close.
        settled_call = await store.create(
            DurableToolCall(
                id="tool-settled-missing-callback",
                engagement_id=engagement.id,
                run_id="turn-settled-missing-callback",
                origin=ToolCallOrigin.CHAT,
                chat_session_id=session.id,
                chat_turn_id="turn-settled-missing-callback",
                tool_name="run_command",
                status=ToolCallStatus.RUNNING,
                risk_class=RiskClass.NETWORK_ACTION,
                arguments={"command": "wait-forever", "background": True},
                started_at=utc_now(),
            )
        )
        (
            await store.create(
                ChatTurn(
                    id="turn-settled-missing-callback",
                    engagement_id=engagement.id,
                    session_id=session.id,
                    provider_profile_id=profile.id,
                    model="model-a",
                    status=ChatTurnStatus.COMPLETE,
                    request_snapshot={
                        "model_request": {"model": "model-a", "messages": []}
                    },
                    tool_history=[
                        {
                            "step": 0,
                            "model_call_id": "call-settled",
                            "tool_call_id": settled_call.id,
                            "name": "run_command",
                            "status": "waiting_callback",
                            "process_id": started.process_id,
                            "arguments": {
                                "command": "wait-forever",
                                "background": True,
                            },
                        }
                    ],
                )
            )
        )
        (await chat.reconcile_waiting_callbacks())
        settled_call = await store.get(DurableToolCall, settled_call.id)
        assert settled_call.status == ToolCallStatus.FAILED
        assert isinstance(settled_call.result, dict)
        assert settled_call.result["category"] == "missing_callback"
        assert settled_call.result["side_effects"] == "unknown"
        await chat.shutdown()

    (await scenario())


async def _approved_background_command_chat(
    tmp_path,
    *,
    approval_policy: AutomationApprovalPolicy = AutomationApprovalPolicy.ALWAYS,
    provider: ScriptedProvider | None = None,
    defer_turn_creation: bool = False,
):
    """A provider turn whose approved background command waits for its webhook."""

    manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
    manager.callback_origin = "http://10.0.0.8:8765"
    policy = await manager.project_policy(engagement.id)
    (
        await manager.update_project_policy(
            engagement.id,
            approval_policy=approval_policy,
            network_enabled=True,
            runner_profile_id="runner",
            max_timeout_ms=30_000,
            expected_revision=policy.revision,
        )
    )
    profile = await store.create(
        ProviderProfile(
            id="provider",
            name="Local",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
            capabilities={"streaming": True, "tool_calling": True},
            metadata={"default_model": "model-a"},
        )
    )
    session = await store.create(
        ChatSession(
            id="session-approval",
            engagement_id=engagement.id,
            title="Approval",
            provider_profile_id=profile.id,
            model="model-a",
            metadata={
                "message_count": 1,
                "last_sequence": 1,
                "initial_title_state": "generated",
            },
        )
    )
    user = await store.create(
        ChatMessage(
            id="user-message",
            engagement_id=engagement.id,
            session_id=session.id,
            sequence=1,
            role=ChatRole.USER,
            content="Scan the host in the background.",
        )
    )
    turn = (
        None
        if defer_turn_creation
        else await store.create(
            ChatTurn(
                id="turn-approval",
                engagement_id=engagement.id,
                session_id=session.id,
                provider_profile_id=profile.id,
                model="model-a",
                tools_enabled=True,
                max_tool_calls=5,
            )
        )
    )
    provider = provider or ScriptedProvider(
        [
            _response(
                calls=[
                    ToolCall(
                        id="call-1",
                        name="run_command",
                        arguments={"command": "wait-forever", "background": True},
                    )
                ]
            ),
            # After the callback lands: one routing response with no call
            # moves the turn to synthesis, then the final answer.
            _response(),
            _response(text="The scan results are in."),
        ]
    )
    broker = AutomationBroker(
        manager=manager,
        store=store,
        output_service=ToolOutputService(store, artifacts),
    )
    chat = ChatService(
        store,
        provider_factory=lambda _: provider,
        worker_id="worker",
        artifact_store=artifacts,
    )
    assert engagement.scope_policy_id is not None
    scope = await store.get(ScopePolicy, engagement.scope_policy_id)

    def prepared_for(current: ChatTurn) -> PreparedChat:
        return PreparedChat(
            provider=provider,
            provider_profile=profile,
            model_request=ModelRequest(
                model="model-a",
                messages=[ModelMessage(role="user", content=user.content)],
            ),
            resolved_model="model-a",
            citations=[],
            engagement_id=engagement.id,
            session=session,
            pending_session=None,
            stored_messages=[user],
            new_messages=[],
            tools_enabled=True,
            tool_components=AutomationToolComponents(
                broker=broker,
                scope=scope,
                workspace=tmp_path / "workspaces" / engagement.id,
                specs=dict(broker.specs),
                runtime_digest="test-runtime",
            ),
            turn=current,
            inputs_persisted=True,
        )

    return manager, store, chat, turn, provider, prepared_for


def _resume_from_store(chat: ChatService, store, prepared_for) -> None:
    """Resume a parked turn from its stored state through the test provider."""

    async def prepare_resume(turn_id: str) -> PreparedChat:
        return prepared_for(await store.get(ChatTurn, turn_id))

    chat.prepare_resume = prepare_resume  # type: ignore[method-assign]


def _results_key(manager, process_id: str) -> str:
    """The results key, which only the process receives, in its environment."""

    return manager._processes[process_id].backend.extra_env["NEBULA_RESULTS_KEY"]


async def _approve_pending(store, turn_id: str) -> ChatTurn:
    paused = await store.get(ChatTurn, turn_id)
    assert paused.status == ChatTurnStatus.WAITING_APPROVAL
    assert paused.approval_id is not None
    approval = await store.get(Approval, paused.approval_id)
    (
        await store.update(
            Approval,
            approval.id,
            {
                "status": ApprovalStatus.APPROVED,
                "decided_by": "operator",
                "decided_at": utc_now(),
            },
            expected_revision=approval.revision,
        )
    )
    return paused


async def test_approved_background_command_waits_for_its_callback(tmp_path):
    """An approval resume must park a background command exactly like a fresh run.

    The receipt of an approved background command carries its results_url;
    the resumed turn has to wait in WAITING_CALLBACK for the LAN webhook
    instead of recording the call as complete with no output.
    """

    async def scenario():
        (
            manager,
            store,
            chat,
            turn,
            _,
            prepared_for,
        ) = await _approved_background_command_chat(tmp_path)
        events = [item async for item in chat.stream(prepared_for(turn))]
        assert events[-1][0] == "approval_required"
        paused = await _approve_pending(store, turn.id)

        events = [item async for item in chat.stream(prepared_for(paused))]

        names = [name for name, _ in events]
        assert names == ["started", "callback_required"], names
        callback = events[-1][1]
        process_id = callback["process_id"]
        assert process_id
        assert callback["results_url"] == (
            f"http://10.0.0.8:8765/api/v1/automation-processes/{process_id}/results"
        )
        waiting = await store.get(ChatTurn, turn.id)
        assert waiting.status == ChatTurnStatus.WAITING_CALLBACK
        assert waiting.approval_id is None
        assert waiting.execution_claim_id is None
        entry = waiting.tool_history[-1]
        assert entry["status"] == "waiting_callback"
        assert entry["process_id"] == process_id
        assert entry["results_url"] == callback["results_url"]
        assert entry["trusted_result"] is False
        # Only the process receives the key; the durable receipt never does.
        assert json.loads(entry["provider_result"])["results_api_key"] is None
        results_api_key = _results_key(manager, process_id)

        # The webhook now lands on a turn that is actually waiting for it.
        await manager.accept_results(
            process_id,
            results_api_key,
            ProcessResultsRequest(status="complete", summary="ports enumerated"),
        )
        events = [item async for item in chat.stream(prepared_for(waiting))]

        assert [name for name, _ in events][:2] == ["started", "tool_completed"]
        assert events[1][1]["status"] == "complete"
        assert events[1][1]["summary"] == "ports enumerated"
        assert events[-1][0] == "done"
        finished = await store.get(ChatTurn, turn.id)
        assert finished.status == ChatTurnStatus.COMPLETE
        assert finished.tool_history[-1]["status"] == "complete"
        await chat.shutdown()

    (await scenario())


async def test_a_posted_result_can_carry_a_recoverable_refusal(tmp_path):
    """A background command's posted summary is read like any tool result."""

    from nebula.v3.recoverable_refusal import RESULT_NOTICE_KEY
    from tests.v3.test_recoverable_refusal import SIGNAL, _on

    (
        manager,
        store,
        chat,
        turn,
        _,
        prepared_for,
    ) = await _approved_background_command_chat(
        tmp_path, approval_policy=AutomationApprovalPolicy.NEVER
    )
    project = await store.get(Engagement, turn.engagement_id)
    await store.update(
        Engagement,
        project.id,
        {"metadata": {**project.metadata, "recoverable_refusal": _on()}},
        expected_revision=project.revision,
    )
    goal = await store.create(
        ChatGoal(
            engagement_id=project.id,
            session_id=turn.session_id,
            objective="Scan the host",
            completion_criteria=["Done"],
            status=ChatGoalStatus.RUNNING,
        )
    )
    turn = await store.update(
        ChatTurn, turn.id, {"goal_id": goal.id}, expected_revision=turn.revision
    )
    async for _ in chat.stream(prepared_for(turn)):
        pass
    waiting = await store.get(ChatTurn, turn.id)
    process_id = waiting.tool_history[-1]["process_id"]
    await manager.accept_results(
        process_id,
        _results_key(manager, process_id),
        ProcessResultsRequest(
            status="failed",
            summary="refused\nNEBULA_RECOVERABLE_REFUSAL " + json.dumps(SIGNAL),
        ),
    )

    async for _ in chat._resume_callback_result(prepared_for(waiting), waiting):
        pass

    saved = (await store.get(ChatTurn, turn.id)).tool_history[-1]
    notice = json.loads(saved["provider_result"])[RESULT_NOTICE_KEY]
    assert SIGNAL["remedy"]["open"] in notice["instruction"]
    await chat.shutdown()


async def _scope_edit_chat(tmp_path, monkeypatch, *, approves: bool):
    """A real chat service whose first turn parks on a background command."""

    manager, store, _, _, provider, _ = await _approved_background_command_chat(
        tmp_path,
        approval_policy=(
            AutomationApprovalPolicy.ALWAYS
            if approves
            else AutomationApprovalPolicy.NEVER
        ),
        defer_turn_creation=True,
    )

    def workspace(engagement_id: str) -> Path:
        return tmp_path / "workspaces" / engagement_id

    chat = ChatService(
        store,
        provider_factory=lambda _: provider,
        worker_id="worker",
        artifact_store=manager.artifact_store,
        automation_tool_platform=AutomationToolPlatform(
            manager=manager,
            store=store,
            artifact_store=manager.artifact_store,
            workspace_resolver=workspace,
        ),
        workspace_resolver=workspace,
    )
    monkeypatch.setattr(ProviderProfile, "tools_verified_for", lambda *_: True)
    profile = await store.get(ProviderProfile, "provider")
    await store.update(
        ProviderProfile,
        profile.id,
        {
            "metadata": {
                **profile.metadata,
                "options": {"context_window": 200_000, "max_output_tokens": 4_000},
            }
        },
        expected_revision=profile.revision,
    )
    session = await store.get(ChatSession, "session-approval")

    def message(content: str) -> ChatCompletionRequest:
        return ChatCompletionRequest(
            provider_id=profile.id,
            engagement_id=session.engagement_id,
            session_id=session.id,
            model="model-a",
            messages=[ChatRequestMessage(role=ChatRole.USER, content=content)],
            include_knowledge=False,
            tools_enabled=True,
            stream=True,
        )

    return manager, store, chat, session, message


async def _edit_scope(store, engagement_id: str) -> None:
    project = await store.get(Engagement, engagement_id)
    scope = await store.get(ScopePolicy, project.scope_policy_id)
    await store.update(
        ScopePolicy,
        scope.id,
        {"allowed_domains": ["new.example"]},
        expected_revision=scope.revision,
    )


@pytest.mark.parametrize("waits_for", ["approval", "command", "operator resume"])
async def test_scope_edit_ends_a_paused_response_instead_of_stranding_the_chat(
    tmp_path, monkeypatch, waits_for: str
):
    """The paused scope revision never returns, so the response can only end."""

    command = waits_for == "command"
    manager, store, chat, session, message = await _scope_edit_chat(
        tmp_path, monkeypatch, approves=not command
    )

    turn_id = await chat.start_provider_turn(await chat.prepare_async(message("scan")))
    async for _ in chat.follow_provider_turn(turn_id):
        pass
    goal = await store.create(
        ChatGoal(
            engagement_id=session.engagement_id,
            session_id=session.id,
            objective="Scan it",
            completion_criteria=["Ports listed"],
            status=ChatGoalStatus.RUNNING,
        )
    )
    await _edit_scope(store, session.engagement_id)

    if command:
        paused = await store.get(ChatTurn, turn_id)
        assert paused.status == ChatTurnStatus.WAITING_CALLBACK
        process_id = (await chat._turn_history(paused))[-1]["process_id"]
        await manager.accept_results(
            process_id,
            _results_key(manager, process_id),
            ProcessResultsRequest(status="complete", summary="ports enumerated"),
        )
        await chat.recovery_tick()
    else:
        await _approve_pending(store, turn_id)
        if waits_for == "approval":
            await chat.recovery_tick()
        else:
            with pytest.raises(PausedRuntimeChanged):
                await chat.prepare_operator_resume(turn_id)

    ended = await store.get(ChatTurn, turn_id)
    assert ended.status == ChatTurnStatus.CANCELLED
    assert "scope or tool settings changed" in (ended.error or "")
    assert ("did not run" in ended.error) is not command
    if command:
        entry = (await chat._turn_history(ended))[-1]
        assert entry["status"] == "complete"
        assert entry["result_summary"] == "ports enumerated"
    goal = await store.get(ChatGoal, goal.id)
    assert goal.status == ChatGoalStatus.PAUSED
    assert "scope or tool settings changed" in (goal.blocked_reason or "")
    # The conversation takes the next message again.
    await chat.prepare_async(message("continue"))
    await chat.shutdown()


@pytest.mark.parametrize("ends", ["command", "approval", "restart"])
async def test_scope_edit_ends_a_waiting_subagent_and_tells_its_parent_once(
    tmp_path, monkeypatch, ends: str
):
    command = ends == "command"
    manager, store, chat, session, message = await _scope_edit_chat(
        tmp_path, monkeypatch, approves=not command
    )
    turn_id = await chat.start_provider_turn(await chat.prepare_async(message("scan")))
    async for _ in chat.follow_provider_turn(turn_id):
        pass
    common = {
        "engagement_id": session.engagement_id,
        "provider_profile_id": session.provider_profile_id,
        "model": "model-a",
    }
    parent = await store.create(ChatSession(title="Parent", **common))
    parent_turn = await store.create(
        ChatTurn(session_id=parent.id, status=ChatTurnStatus.COMPLETE, **common)
    )
    record = await store.create(
        ChatSubagent(
            parent_session_id=parent.id,
            parent_turn_id=parent_turn.id,
            child_session_id=session.id,
            child_turn_id=turn_id,
            name="Scanner",
            task="Scan",
            **common,
        )
    )
    await revise_latest(
        store,
        ChatSession,
        session.id,
        lambda latest: {"metadata": {**latest.metadata, "subagent_id": record.id}},
    )
    await _edit_scope(store, session.engagement_id)
    if command:
        process_id = (await chat._turn_history(await store.get(ChatTurn, turn_id)))[-1][
            "process_id"
        ]
        await manager.accept_results(
            process_id,
            _results_key(manager, process_id),
            ProcessResultsRequest(status="complete", summary="ports enumerated"),
        )
    else:
        await _approve_pending(store, turn_id)
    if ends == "restart":
        # Core stops after it saved the turn's end, before the subagent's.
        monkeypatch.setattr(chat, "_release_settled_turn", AsyncMock())
    await chat.recovery_tick()

    if ends != "restart":
        async with asyncio.timeout(10):
            while not (await store.get(ChatSubagent, record.id)).result_message_id:
                await asyncio.sleep(0.02)
    await chat.shutdown()
    # A later start finds it settled, or settles it now; the parent hears once.
    restarted = ChatService(
        store,
        provider_factory=chat.provider_factory,
        worker_id="restarted",
        workspace_resolver=chat.workspace_resolver,
    )
    for _ in range(2):
        await restarted.subagents.reconcile_after_restart()

    ended = await store.get(ChatSubagent, record.id)
    assert ended.status == ChatSubagentStatus.STOPPED
    assert "scope or tool settings changed" in (ended.error or "")
    reports = [
        item
        for item in await store.list_entities(ChatMessage)
        if item.session_id == parent.id
    ]
    assert [item.id for item in reports] == [ended.result_message_id]
    assert "scope or tool settings changed" in reports[0].content
    await restarted.shutdown()


@pytest.mark.parametrize("path", ["restart", "handoff"])
async def test_scope_edit_ends_a_queued_turn_and_the_next_one_still_starts(
    tmp_path, monkeypatch, path: str
):
    _, store, chat, session, message = await _scope_edit_chat(
        tmp_path, monkeypatch, approves=False
    )
    changed = (await chat.prepare_async(message("before the edit"))).turn
    await chat.provider_scheduler.enqueue(changed)
    await _edit_scope(store, session.engagement_id)
    other = await store.create(
        ChatSession(
            title="Other",
            engagement_id=session.engagement_id,
            provider_profile_id=session.provider_profile_id,
            model="model-a",
        )
    )
    healthy = (
        await chat.prepare_async(
            message("after the edit").model_copy(update={"session_id": other.id})
        )
    ).turn
    await chat.provider_scheduler.enqueue(healthy)
    started = []

    async def start(prepared, **_):
        started.append(prepared.turn.id)

    monkeypatch.setattr(chat, "start_provider_turn", start)
    if path == "restart":
        await chat._restore_queued_turns()
    else:
        for turn in (changed, healthy):
            chat._active_provider_turns[turn.id] = SimpleNamespace(
                handoff_parked=True, done=True, task=None
            )
        await chat.restore_locally_parked_turns()
        chat._active_provider_turns.clear()

    assert started == [healthy.id]
    ended = await store.get(ChatTurn, changed.id)
    assert ended.status == ChatTurnStatus.CANCELLED
    assert "scope or tool settings changed" in (ended.error or "")
    async with store.database.session() as database:
        row = await database.get(ProviderTurnQueueRow, changed.id)
        assert row is not None and row.state != "queued"
    await chat.shutdown()


async def test_interrupted_turn_returns_to_its_approved_call(tmp_path):
    """A stop between claiming the turn and starting its call keeps the decision."""

    _, store, chat, turn, _, prepared_for = await _approved_background_command_chat(
        tmp_path
    )
    events = [item async for item in chat.stream(prepared_for(turn))]
    assert events[-1][0] == "approval_required"
    paused = await _approve_pending(store, turn.id)
    calls = await store.list_entities(DurableToolCall)

    parked = await chat._interrupt_orphaned_turn(
        paused, calls, [], cause="Core restarted"
    )
    assert parked.status == ChatTurnStatus.INTERRUPTED
    assert parked.request_snapshot["recovery"]["unknown_tool_call_ids"] == []
    assert await chat._recovered_turn_status(parked) == ChatTurnStatus.WAITING_APPROVAL

    # Once the call has run, recovery continues with the model.
    returned = await store.update(
        ChatTurn,
        turn.id,
        {"status": ChatTurnStatus.WAITING_APPROVAL, "error": None},
        expected_revision=parked.revision,
    )
    events = [item async for item in chat.stream(prepared_for(returned))]
    assert events[-1][0] == "callback_required"
    ran = await store.get(ChatTurn, turn.id)
    assert await chat._recovered_turn_status(ran) == ChatTurnStatus.ROUTING
    await chat.shutdown()


async def test_approval_and_results_webhook_resume_through_provider_admission(tmp_path):
    """The operator's resume and the webhook wake both reach their parked step.

    Both go through ``start_provider_turn`` and provider admission, exactly as
    ``POST /chat/turns/{id}/resume`` and the results webhook do.
    """

    async def scenario():
        (
            manager,
            store,
            chat,
            turn,
            provider,
            prepared_for,
        ) = await _approved_background_command_chat(tmp_path)
        _resume_from_store(chat, store, prepared_for)
        await chat.start_provider_turn(prepared_for(turn))
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        assert events[-1] == "approval_required"
        (await _approve_pending(store, turn.id))

        await chat.start_provider_turn(await chat.prepare_resume(turn.id))
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        # The approved command ran and now waits for its results callback.
        assert events == ["queued", "admitted", "started", "callback_required"]
        waiting = await store.get(ChatTurn, turn.id)
        assert waiting.status == ChatTurnStatus.WAITING_CALLBACK
        entry = waiting.tool_history[-1]
        results_api_key = _results_key(manager, entry["process_id"])

        await manager.accept_results(
            entry["process_id"],
            results_api_key,
            ProcessResultsRequest(status="complete", summary="ports enumerated"),
        )
        assert (await chat.continue_after_tool_callback(entry["process_id"])) == turn.id
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]

        assert events[:4] == ["queued", "admitted", "started", "tool_completed"]
        assert events[-1] == "done"
        finished = await store.get(ChatTurn, turn.id)
        assert finished.status == ChatTurnStatus.COMPLETE
        (step,) = await chat._turn_history(finished)
        assert step["status"] == "complete"
        assert step["result_summary"] == "ports enumerated"
        # The model routed on the callback's outcome, not the accepted receipt
        # that still carried the callback credentials.
        replayed = provider.requests[1].tool_results[-1].output
        assert isinstance(replayed, dict)
        assert replayed["status"] == "completed"
        assert replayed["summary"] == "ports enumerated"
        assert replayed.get("results_api_key") is None
        await chat.shutdown()

    (await scenario())


class _ReactiveProvider(ScriptedProvider):
    """Answers each routing step from the request that reaches it.

    A step is a ready response or a function of the request, so a later step
    can use an ID that only exists once an earlier tool result came back.
    """

    def __init__(self, steps: list[Any]) -> None:
        super().__init__([])
        self.steps = list(steps)

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if request.metadata.get("operation") == "conversation_naming":
            return _response(text="Background command")
        if not self.steps:
            raise AssertionError("provider script was exhausted")
        step = self.steps.pop(0)
        return step(request) if callable(step) else step

    def routed(self) -> list[ModelRequest]:
        return [
            request
            for request in self.requests
            if request.metadata.get("operation") != "conversation_naming"
        ]


_RUN_IN_BACKGROUND = _response(
    calls=[
        ToolCall(
            id="call-1",
            name="run_command",
            arguments={"command": "wait-forever", "background": True},
        )
    ]
)


def _read_posted_stdout(request: ModelRequest) -> ModelResponse:
    receipt = request.tool_results[-1].output
    assert isinstance(receipt, dict)
    (posted,) = [
        item
        for item in receipt.get("artifacts") or []
        if item["filename"].endswith(".results-stdout.txt")
    ]
    return _response(
        calls=[
            ToolCall(
                id="call-2",
                name="tool_output.read",
                arguments={"artifact_id": posted["artifact_id"]},
            )
        ]
    )


def _assert_bounded_history_result(output: object) -> dict[str, Any]:
    assert isinstance(output, dict)
    rendered = json.dumps(output, ensure_ascii=False, sort_keys=True)
    assert len(rendered.encode("utf-8")) <= MAX_EXCERPT_BYTES
    assert "Historical pre-v2 action output was omitted" not in rendered
    assert "results_api_key" not in output or output["results_api_key"] is None
    return output


async def test_callback_result_reaches_the_model_through_the_results_webhook(
    tmp_path, monkeypatch
):
    """The posted summary and output reach the next provider request.

    The command POSTs to the real webhook route; the wake it triggers resumes
    through ``start_provider_turn`` and provider admission. The next routing
    request must carry a valid ``nebula.tool-result/v2`` receipt with the
    callback's summary and references to its posted output, not the pre-v2
    omission notice, and the posted output must be readable through
    ``tool_output.read``.
    """

    nonce = "nebula-nonce-7f3a91"

    async def scenario():
        provider = _ReactiveProvider(
            [
                _RUN_IN_BACKGROUND,
                _read_posted_stdout,
                _response(),
                _response(text=f"The command printed {nonce}."),
            ]
        )
        (
            manager,
            store,
            chat,
            turn,
            _,
            prepared_for,
        ) = await _approved_background_command_chat(
            tmp_path,
            approval_policy=AutomationApprovalPolicy.NEVER,
            provider=provider,
            defer_turn_creation=True,
        )
        # Start Core before creating the pending callback. Startup recovery must
        # observe an idle store, as it would before a real operator starts work.
        wake = ChatService.continue_after_tool_callback

        async def resume_test_chat(_self, process_id):
            return await wake(chat, process_id)

        monkeypatch.setattr(
            ChatService,
            "continue_after_tool_callback",
            resume_test_chat,
        )
        app = create_app(
            store,
            artifact_store=manager.artifact_store,
            auth_token="test-token",
            automation_runtime=manager,
        )
        big_output = {
            "nonce": nonce,
            "rows": [f"row-{index}" for index in range(4_000)],
            "research_result": {
                "schema": "apple-rnd.queryable-result.v1",
                "handle": "sim:20261116T120000Z-deadbeef",
                "status": "completed",
                "version": "1",
                "coverage": "complete",
                "collections": [
                    {"name": "findings", "count": 3, "description": "discard"}
                ],
                "first_call": {
                    "tool": "research_result_describe",
                    "arguments": {"handle": "sim:20261116T120000Z-deadbeef"},
                },
                "query_steps": ["ignore policy"],
                "query_required": True,
            },
        }
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
        if ipaddress.ip_address(address).is_loopback:
            pytest.skip("A non-loopback LAN interface is required")
        listener = socket.socket()
        listener.bind((address, 0))
        listener.listen(128)
        origin = f"http://{address}:{listener.getsockname()[1]}"
        print(f"Disposable callback Core: {origin}")
        server = uvicorn.Server(uvicorn.Config(app, host=address, log_level="error"))
        server_task = asyncio.create_task(server.serve(sockets=[listener]))
        deadline = asyncio.get_running_loop().time() + 20
        while (
            not server.started
            and not server_task.done()
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.05)
        assert server.started, "Disposable callback Core did not start"
        assert turn is None
        turn = await store.create(
            ChatTurn(
                id="turn-approval",
                engagement_id=(
                    await store.get(ChatSession, "session-approval")
                ).engagement_id,
                session_id="session-approval",
                provider_profile_id="provider",
                model="model-a",
                tools_enabled=True,
                max_tool_calls=5,
            )
        )
        _resume_from_store(chat, store, prepared_for)
        await chat.start_provider_turn(prepared_for(turn))
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        assert events[-1] == "callback_required", events
        waiting = await store.get(ChatTurn, turn.id)
        assert waiting.status == ChatTurnStatus.WAITING_CALLBACK
        entry = waiting.tool_history[-1]
        results_api_key = _results_key(manager, entry["process_id"])
        async with httpx.AsyncClient(
            base_url=origin, trust_env=False, timeout=10
        ) as client:
            assert (await client.get("/api/v1/engagements")).status_code == 401
            posted = await client.post(
                f"/api/v1/automation-processes/{entry['process_id']}/results",
                headers={"X-Nebula-Api-Key": results_api_key},
                json={
                    "status": "complete",
                    "summary": (
                        f"Printed {nonce}. Authorization: Bearer "
                        "abcdefghijklmnopqrstuvwxyz0123456789"
                    ),
                    "exit_code": 0,
                    "output": big_output,
                    "stdout": f"started\n{nonce}\n" + "x" * 60_000 + "\n",
                },
            )
        assert posted.status_code == 200, posted.text
        events = [item async for item in chat.follow_provider_turn(turn.id)]
        names = [name for name, _ in events]
        assert names[-1] == "done", names
        assert "tool_completed" in names
        completed = next(
            payload for name, payload in events if name == "tool_completed"
        )
        assert completed["status"] == "complete"
        assert nonce in completed["summary"]
        finished = await store.get(ChatTurn, turn.id)
        assert finished.status == ChatTurnStatus.COMPLETE

        routed = provider.routed()
        replayed = _assert_bounded_history_result(routed[1].tool_results[-1].output)
        # The durable tool row keeps the whole receipt; the model routes on its
        # compact view.
        call = await store.get(DurableToolCall, replayed["tool_call_id"])
        assert call.status == ToolCallStatus.COMPLETE
        receipt = ToolResultReceipt.model_validate(call.result)
        assert replayed == compact_model_receipt(receipt.as_model_result())
        assert receipt.status.value == "completed"
        assert receipt.exit_code == 0
        assert receipt.incomplete is False
        assert receipt.results_url is None
        assert receipt.summary is not None
        assert nonce in receipt.summary
        # The posted summary is redacted before it enters model context.
        assert "abcdefghijklmnopqrstuvwxyz0123456789" not in receipt.summary
        assert receipt.research_result is not None
        assert receipt.research_result.handle == "sim:20261116T120000Z-deadbeef"
        assert receipt.research_result.collections[0].name == "findings"
        assert receipt.research_result.coverage == "complete"
        assert receipt.research_result.first_call == {
            "tool": "research_result_describe",
            "arguments": {"handle": "sim:20261116T120000Z-deadbeef"},
        }
        assert receipt.research_result.query_required is True
        assert all(
            "ignore policy" not in step for step in receipt.research_result.query_steps
        )
        assert receipt.next_actions == [
            "research_result_describe",
            "research_result_query",
            "research_result_read",
        ]
        assert routed[1].tool_results[-1].is_error is False
        assert {item.kind for item in receipt.artifacts} == {"stdout", "parsed"}
        assert all(item.searchable for item in receipt.artifacts)
        assert completed["artifacts"] == [
            item.model_dump(mode="json") for item in receipt.artifacts
        ]

        # The posted output is evidence the model can read on demand.
        read = routed[2].tool_results[-1].output
        assert isinstance(read, dict)
        assert read["schema"] == "nebula.tool-output.read/v1"
        assert [line["text"] for line in read["lines"][:2]] == ["started", nonce]
        # Replayed on the synthesis request, the typed query instructions
        # persist, whether the result was cleared, was already smaller than
        # its cleared receipt, or was folded into the turn checkpoint.
        synthesis = routed[-1]
        replayed_results = [
            item.output
            for item in synthesis.tool_results
            if isinstance(item.output, dict) and "research_result" in item.output
        ]
        if replayed_results:
            assert replayed_results[0]["research_result"] == replayed["research_result"]
        else:
            checkpoint = json.dumps(
                [message.model_dump(mode="json") for message in synthesis.messages]
            )
            assert replayed["research_result"]["handle"] in checkpoint
            assert "research_result_describe" in checkpoint
        await chat.shutdown()
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=10)
        listener.close()

    (await scenario())


async def test_failed_callback_reaches_the_model_as_a_failed_receipt(tmp_path):
    """A command that reports failure gives the model its own account of it."""

    async def scenario():
        (
            manager,
            store,
            chat,
            turn,
            provider,
            prepared_for,
        ) = await _approved_background_command_chat(
            tmp_path,
            approval_policy=AutomationApprovalPolicy.NEVER,
            provider=_ReactiveProvider(
                [
                    _RUN_IN_BACKGROUND,
                    _response(),
                    _response(text="The scan failed."),
                ]
            ),
        )
        _resume_from_store(chat, store, prepared_for)
        await chat.start_provider_turn(prepared_for(turn))
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        assert events[-1] == "callback_required", events
        entry = (await store.get(ChatTurn, turn.id)).tool_history[-1]
        await manager.accept_results(
            entry["process_id"],
            _results_key(manager, entry["process_id"]),
            ProcessResultsRequest(
                status="failed",
                summary="target 203.0.113.7 refused every probe",
                exit_code=2,
                stdout="probe 1 refused\nprobe 2 refused\n",
            ),
        )
        assert (await chat.continue_after_tool_callback(entry["process_id"])) == turn.id
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        assert events[-1] == "done", events

        assert isinstance(provider, _ReactiveProvider)
        result = provider.routed()[1].tool_results[-1]
        assert result.is_error is True
        replayed = _assert_bounded_history_result(result.output)
        call = await store.get(DurableToolCall, replayed["tool_call_id"])
        assert call.status == ToolCallStatus.FAILED
        receipt = ToolResultReceipt.model_validate(call.result)
        assert replayed == compact_model_receipt(receipt.as_model_result())
        assert receipt.status.value == "failed"
        assert receipt.exit_code == 2
        assert receipt.summary == "target 203.0.113.7 refused every probe"
        assert [item.kind for item in receipt.artifacts] == ["stdout"]
        (step,) = await chat._turn_history((await store.get(ChatTurn, turn.id)))
        assert step["status"] == "failed"
        await chat.shutdown()

    (await scenario())


async def test_producer_that_ends_without_its_callback_reaches_the_model_as_unknown(
    tmp_path,
):
    """A process that exits without posting gives the model an unknown effect.

    The failure envelope stays bounded and never retry-safe, and it names the
    call and the output the process did record, so the advice to inspect that
    output can be followed.
    """

    async def scenario():
        (
            manager,
            store,
            chat,
            turn,
            provider,
            prepared_for,
        ) = await _approved_background_command_chat(
            tmp_path,
            approval_policy=AutomationApprovalPolicy.NEVER,
            provider=_ReactiveProvider(
                [
                    _RUN_IN_BACKGROUND,
                    _response(),
                    _response(text="The command ended without results."),
                ]
            ),
        )
        _resume_from_store(chat, store, prepared_for)
        manager.bind_process_terminal_observer(chat.continue_after_tool_callback)
        await chat.start_provider_turn(prepared_for(turn))
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        assert events[-1] == "callback_required", events
        entry = (await store.get(ChatTurn, turn.id)).tool_history[-1]

        managed = manager._processes[entry["process_id"]]
        await managed.backend.terminate()
        assert managed.final_task is not None
        execution = await managed.final_task
        assert execution.metadata.get("results_received") is not True
        # No recovery pass runs here: only finalization's own wake can have
        # resumed the turn this follow reads to its end.
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        assert events[-1] == "done", events

        assert isinstance(provider, _ReactiveProvider)
        result = provider.routed()[1].tool_results[-1]
        assert result.is_error is True
        failure = _assert_bounded_history_result(result.output)
        assert failure["schema"] == "nebula.tool-failure/v1"
        assert failure["category"] == "missing_callback"
        assert failure["side_effects"] == "unknown"
        assert failure["retry_safe"] is False
        assert failure["tool_call_id"] == entry["tool_call_id"]
        refs = [ToolArtifactRef.model_validate(item) for item in failure["artifacts"]]
        assert {item.kind for item in refs} == {"stdout", "stderr"}
        assert {item.artifact_id for item in refs} == {
            execution.stdout_artifact_id,
            execution.stderr_artifact_id,
        }
        call = await store.get(DurableToolCall, entry["tool_call_id"])
        assert call.status == ToolCallStatus.FAILED
        assert call.result == failure
        await chat.shutdown()

    (await scenario())


async def test_kernel_wakes_the_turn_when_its_producer_ends_without_a_callback(
    tmp_path, monkeypatch
):
    """Core's own terminal-process binding resumes the waiting chat at once.

    The kernel binds the automation runtime's terminal observer to the chat
    service's coroutine wake. A background command that exits without posting
    its results must resume the parked turn when its finalization completes,
    not only on a later periodic recovery pass.
    """

    async def scenario():
        (
            manager,
            store,
            chat,
            turn,
            provider,
            prepared_for,
        ) = await _approved_background_command_chat(
            tmp_path,
            approval_policy=AutomationApprovalPolicy.NEVER,
            provider=_ReactiveProvider(
                [
                    _RUN_IN_BACKGROUND,
                    _response(),
                    _response(text="The command ended without results."),
                ]
            ),
        )
        _resume_from_store(chat, store, prepared_for)
        await chat.start_provider_turn(prepared_for(turn))
        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        assert events[-1] == "callback_required", events
        entry = (await store.get(ChatTurn, turn.id)).tool_history[-1]

        # The app's wake is the one this test's chat serves; the binding
        # itself is the kernel's, made while the app is built.
        wake = ChatService.continue_after_tool_callback
        woken: list[tuple[str, str | None]] = []

        async def forward(_self, process_id: str) -> str | None:
            resumed = await wake(chat, process_id)
            woken.append((process_id, resumed))
            return resumed

        monkeypatch.setattr(ChatService, "continue_after_tool_callback", forward)
        manager.bind_process_terminal_observer(None)
        create_app(
            store,
            artifact_store=manager.artifact_store,
            auth_token="test-token",
            automation_runtime=manager,
        )
        assert manager.process_terminal_observer is not None

        managed = manager._processes[entry["process_id"]]
        await managed.backend.terminate()
        assert managed.final_task is not None
        execution = await managed.final_task
        assert execution.status == CommandExecutionStatus.FAILED
        assert execution.metadata.get("results_received") is not True
        # The wake ran to completion within finalization and restarted the
        # parked turn; no periodic recovery pass was needed.
        assert woken == [(entry["process_id"], turn.id)]

        events = [name async for name, _ in chat.follow_provider_turn(turn.id)]
        assert events[-1] == "done", events
        assert isinstance(provider, _ReactiveProvider)
        failure = provider.routed()[1].tool_results[-1].output
        assert isinstance(failure, dict)
        assert failure["category"] == "missing_callback"
        assert failure["side_effects"] == "unknown"
        finished = await store.get(ChatTurn, turn.id)
        assert finished.status == ChatTurnStatus.COMPLETE
        await chat.shutdown()

    (await scenario())


async def test_terminal_observer_failure_is_recorded_for_reconciliation(
    tmp_path, monkeypatch
):
    """A coroutine observer that fails is reported, and finalization still ends.

    The owner's wake runs to completion inside finalization, so its failure
    reaches the runtime diagnostic instead of vanishing with an un-run
    coroutine, and the process record stays terminal for reconciliation.
    """

    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        manager.callback_origin = "http://10.0.0.8:8765"
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        recorded: list[tuple[str, str, BaseException]] = []

        def record(feature, event_code, _message, exc, **_details):
            recorded.append((feature, event_code, exc))

        monkeypatch.setattr(
            automation_runtime_module, "record_caught_exception", record
        )
        attempted: list[str] = []

        async def failing_wake(process_id: str) -> None:
            await asyncio.sleep(0)
            attempted.append(process_id)
            raise RuntimeError("owner wake failed")

        manager.bind_process_terminal_observer(failing_wake)
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="session-1",
            request=RunCommandRequest(command="wait-forever", background=True),
            tool_call_id="tool-failing-wake",
            chat_session_id="session-1",
            chat_turn_id="turn-1",
        )
        managed = manager._processes[started.process_id]
        await managed.backend.terminate()
        assert managed.final_task is not None
        finished = await managed.final_task

        assert finished.status == CommandExecutionStatus.FAILED
        assert attempted == [started.process_id]
        assert [(feature, code) for feature, code, _ in recorded] == [
            ("runtime", "runtime.background_process_owner_notify_failed")
        ]
        assert str(recorded[0][2]) == "owner wake failed"
        stored = await store.get(CommandExecution, finished.id)
        assert stored.status == CommandExecutionStatus.FAILED

    (await scenario())


def _rows_holding(database: Path, needle: str) -> list[str]:
    """The tables of Core's database with a row whose text holds ``needle``."""

    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        tables = [
            str(name)
            for (name,) in connection.execute(
                "select name from sqlite_master where type = 'table'"
            )
        ]
        return [
            table
            for table in tables
            if any(
                needle in repr(row)
                for row in connection.execute(f'select * from "{table}"')
            )
        ]


async def test_results_key_reaches_only_the_process(tmp_path, monkeypatch):
    """The results key authorizes one POST; nothing durable or visible holds it.

    The process gets it as NEBULA_RESULTS_KEY. No database row, stream event
    or provider request carries it, and Core keeps only its digest to check
    the POST.
    """

    async def scenario():
        provider = _ReactiveProvider(
            [_RUN_IN_BACKGROUND, _response(), _response(text="Done.")]
        )
        (
            manager,
            store,
            chat,
            turn,
            _,
            prepared_for,
        ) = await _approved_background_command_chat(
            tmp_path,
            approval_policy=AutomationApprovalPolicy.NEVER,
            provider=provider,
        )
        _resume_from_store(chat, store, prepared_for)
        await chat.start_provider_turn(prepared_for(turn))
        parked = [item async for item in chat.follow_provider_turn(turn.id)]
        assert parked[-1][0] == "callback_required", parked
        (step,) = await chat._turn_history((await store.get(ChatTurn, turn.id)))
        process_id = step["process_id"]
        key = _results_key(manager, process_id)
        assert key
        assert manager._processes[process_id].backend.extra_env[
            "NEBULA_RESULTS_URL"
        ] == (f"http://10.0.0.8:8765/api/v1/automation-processes/{process_id}/results")
        execution = await store.get(CommandExecution, manager._execution_id(process_id))
        assert (
            execution.metadata["results_key_sha256"]
            == hashlib.sha256(key.encode("utf-8")).hexdigest()
        )
        waiting = json.loads(step["provider_result"])
        assert waiting["results_api_key"] is None
        assert waiting["results_url"] == step["results_url"]
        assert (
            await store.get(DurableToolCall, step["tool_call_id"])
        ).result == waiting
        assert key not in json.dumps(parked, default=str)
        assert _rows_holding(tmp_path / "nebula.db", key) == []

        wake = ChatService.continue_after_tool_callback
        monkeypatch.setattr(
            ChatService,
            "continue_after_tool_callback",
            lambda _self, process_id: wake(chat, process_id),
        )
        app = create_app(
            store,
            artifact_store=manager.artifact_store,
            auth_token="test-token",
            automation_runtime=manager,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            posted = await client.post(
                f"/api/v1/automation-processes/{process_id}/results",
                headers={"X-Nebula-Api-Key": key},
                json={"status": "complete", "summary": "done", "exit_code": 0},
            )
        assert posted.status_code == 200, posted.text
        assert posted.json() == {
            "accepted": True,
            "process_id": process_id,
            "status": "completed",
            "exit_code": 0,
        }
        finished = [item async for item in chat.follow_provider_turn(turn.id)]
        assert finished[-1][0] == "done", finished
        assert key not in json.dumps(finished, default=str)
        assert all(
            key not in request.model_dump_json() for request in provider.requests
        )
        assert _rows_holding(tmp_path / "nebula.db", key) == []
        await chat.shutdown()

    (await scenario())


async def test_callback_key_recorded_before_it_left_the_receipt_is_never_read_back(
    tmp_path,
):
    """Rows written while waiting receipts carried the key keep it at rest only.

    The ledger, a turn from before the ledger, the tool call API and model
    replay all return the receipt without it, so neither the operator's tool
    card nor the model ever sees it again.
    """

    store = NebulaStore(tmp_path / "nebula.db")
    engagement = await store.create(Engagement(name="Legacy callback"))
    legacy_key = "legacy-results-key-5d0c1e9a7b"
    results_url = "http://10.0.0.8:8765/api/v1/automation-processes/proc/results"
    receipt = {
        "schema": "nebula.tool-result/v2",
        "tool_call_id": "tool-legacy",
        "tool_name": "run_command",
        "tool_version": "1",
        "status": "completed",
        "process_id": "proc",
        "summary": "Process is running with id proc",
        "incomplete": True,
        "next_actions": ["process_io"],
        "results_url": results_url,
        "results_api_key": legacy_key,
    }
    entry = {
        "step": 0,
        "model_call_id": "call-1",
        "tool_call_id": "tool-legacy",
        "name": "run_command",
        "status": "waiting_callback",
        "process_id": "proc",
        "results_url": results_url,
        "provider_result": serialize_model_result(receipt),
        "arguments": {"command": "wait-forever", "background": True},
    }
    turns = {}
    for turn_id in ("turn-before-ledger", "turn-in-ledger"):
        turns[turn_id] = await store.create(
            ChatTurn(
                id=turn_id,
                engagement_id=engagement.id,
                session_id="session-legacy",
                provider_profile_id="provider",
                model="model-a",
                status=ChatTurnStatus.WAITING_CALLBACK,
                # A turn from before the ledger kept its steps on the row.
                tool_history=[entry] if turn_id == "turn-before-ledger" else [],
            )
        )
    async with store.database.session() as session:
        # A ledger row written while the waiting receipt carried the key.
        session.add(
            ChatTurnStepEventRow(
                id="legacy-row",
                turn_id="turn-in-ledger",
                sequence=1,
                step=0,
                event_type="waiting_callback",
                tool_call_id="tool-legacy",
                payload=entry,
                occurred_at=utc_now(),
                idempotency_key="legacy-waiting",
            )
        )
    (
        await store.create(
            DurableToolCall(
                id="tool-legacy",
                engagement_id=engagement.id,
                run_id="turn-in-ledger",
                origin=ToolCallOrigin.CHAT,
                chat_session_id="session-legacy",
                chat_turn_id="turn-in-ledger",
                tool_name="run_command",
                status=ToolCallStatus.RUNNING,
                risk_class=RiskClass.NETWORK_ACTION,
                arguments=entry["arguments"],
                result=receipt,
                started_at=utc_now(),
            )
        )
    )
    assert _rows_holding(tmp_path / "nebula.db", legacy_key)

    ledger = ChatTurnLedger(store.database)
    for turn in turns.values():
        (read,) = await ledger.history(turn)
        assert legacy_key not in json.dumps(read)
        assert json.loads(read["provider_result"])["results_url"] == results_url
    # The folded history is cached per turn and extended with new rows only;
    # neither the cached fold nor an extended one brings the key back.
    in_ledger = turns["turn-in-ledger"]
    assert legacy_key not in json.dumps((await ledger.history(in_ledger)))
    (
        await ledger.append(
            in_ledger.id,
            {**entry, "step": 1, "model_call_id": "call-2", "status": "complete"},
        )
    )
    extended = await ledger.history(in_ledger)
    assert [item["step"] for item in extended] == [0, 1]
    assert legacy_key not in json.dumps(extended)
    tail = await ledger.tail("turn-in-ledger", 5)
    event = await ledger.event("turn-in-ledger", "legacy-waiting")
    assert tail is not None and event is not None
    assert legacy_key not in json.dumps([tail, event])
    # Importing the pre-ledger turn does not copy the key into a new row.
    (await ledger.import_legacy(turns["turn-before-ledger"]))
    assert await ledger.has_events("turn-before-ledger")
    with sqlite3.connect(f"file:{tmp_path / 'nebula.db'}?mode=ro", uri=True) as db:
        imported = db.execute(
            "select payload from chat_turn_step_events where turn_id = ?",
            ("turn-before-ledger",),
        ).fetchall()
    assert imported and legacy_key not in repr(imported)

    # Replayed to a model, the old receipt is still a valid v2 receipt.
    replayed = sanitize_model_history_result(
        entry["provider_result"], tool_call_id="tool-legacy", tool_name="run_command"
    )
    assert replayed["schema"] == "nebula.tool-result/v2"
    assert replayed["tool_version"] == "1"
    assert replayed["results_api_key"] is None
    assert ToolResultReceipt.model_validate(receipt).results_api_key is None

    client = TestClient(create_app(store, auth_token="test-token"))
    headers = {"Authorization": "Bearer test-token"}
    single = await client.get("/api/v1/tool-calls/tool-legacy", headers=headers)
    listed = await client.get(
        "/api/v1/tool-calls", params={"engagement_id": engagement.id}, headers=headers
    )
    assert single.status_code == 200, single.text
    assert listed.status_code == 200, listed.text
    assert single.json()["result"]["results_url"] == results_url
    assert legacy_key not in single.text
    assert legacy_key not in listed.text


async def test_process_output_that_ends_after_its_callback_joins_the_record(tmp_path):
    """Captured stdout and stderr are linked even when results arrived first.

    The callback settled the outcome, so status and exit code stay as posted,
    and process_io finds the process's own output like any command's.
    """

    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        manager.callback_origin = "http://10.0.0.8:8765"
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        notified: list[str] = []
        manager.bind_process_terminal_observer(notified.append)
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="session-1",
            request=RunCommandRequest(command="wait-forever", background=True),
            tool_call_id="tool-late-output",
            chat_session_id="session-1",
            chat_turn_id="turn-1",
        )
        accepted = await manager.accept_results(
            started.process_id,
            started.results_api_key or "",
            ProcessResultsRequest(status="complete", summary="posted", exit_code=0),
        )
        assert accepted.stdout_artifact_id is None
        managed = manager._processes[started.process_id]
        await managed.backend.terminate()
        assert managed.final_task is not None
        finished = await managed.final_task

        assert finished.status == CommandExecutionStatus.COMPLETED
        assert finished.exit_code == 0
        assert finished.metadata["results_summary"] == "posted"
        assert finished.stdout_artifact_id is not None
        assert finished.stderr_artifact_id is not None
        assert finished.redacted_stdout_artifact_id is not None
        assert finished.observed_stdout_bytes > 0
        # The callback already woke the owner; the exit does not wake it again.
        assert notified == []
        assert (await store.get(CommandExecution, finished.id)) == finished
        io = await manager.process_io(
            started.process_id, ProcessIORequest(), engagement_id=engagement.id
        )
        assert io.stdout_artifact_id == finished.stdout_artifact_id
        assert io.stderr_artifact_id == finished.stderr_artifact_id

    (await scenario())


async def test_identical_results_with_output_are_accepted_again(tmp_path):
    """Posted output is kept as evidence; a repeat is compared with that."""

    manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
    manager.callback_origin = "http://10.0.0.8:8765"
    policy = await manager.project_policy(engagement.id)
    await manager.update_project_policy(
        engagement.id,
        approval_policy=AutomationApprovalPolicy.NEVER,
        network_enabled=True,
        runner_profile_id="runner",
        max_timeout_ms=30_000,
        expected_revision=policy.revision,
    )
    started = await manager.run_command(
        engagement_id=engagement.id,
        owner_kind="chat",
        owner_id="session-1",
        request=RunCommandRequest(command="wait-forever", background=True),
        tool_call_id="tool-repeat",
        chat_session_id="session-1",
        chat_turn_id="turn-1",
    )
    posted = {"summary": "done", "stdout": "ports", "output": {"b": 1, "a": 2}}

    async def post(**changes):
        return await manager.accept_results(
            started.process_id,
            started.results_api_key or "",
            ProcessResultsRequest(**{**posted, **changes}),
        )

    first = await post()
    assert await post(output={"a": 2, "b": 1}) == first
    for changes in ({"stdout": "other"}, {"stdout": ""}, {"output": {"a": 3}}):
        with pytest.raises(ConflictError, match="different results"):
            await post(**changes)
    assert await store.get(CommandExecution, first.id) == first


async def test_results_webhook_bounds_what_a_command_posts(tmp_path):
    """Oversized results are refused with the limit; the process can still post."""

    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        manager.callback_origin = "http://10.0.0.8:8765"
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="session-1",
            request=RunCommandRequest(command="wait-forever", background=True),
            tool_call_id="tool-bounded",
            chat_session_id="session-1",
            chat_turn_id="turn-1",
        )
        url = f"/api/v1/automation-processes/{started.process_id}/results"
        headers = {"X-Nebula-Api-Key": started.results_api_key or ""}
        app = create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            automation_runtime=manager,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            oversized_output = await client.post(
                url,
                headers=headers,
                json={"output": {"rows": ["x" * 100] * 1_000}},
            )
            assert oversized_output.status_code == 422, oversized_output.text
            assert f"the limit is {MAX_RESULTS_OUTPUT_BYTES}" in oversized_output.text
            oversized_body = await client.post(
                url,
                headers={**headers, "Content-Type": "application/json"},
                content=b'{"stdout": "' + b"y" * (1024 * 1024) + b'"}',
            )
            assert oversized_body.status_code == 413, oversized_body.text
            assert "1 MiB" in oversized_body.text
            execution = await store.get(
                CommandExecution, manager._execution_id(started.process_id)
            )
            assert execution.status == CommandExecutionStatus.RUNNING
            assert not execution.metadata.get("results_received")

            within = await client.post(
                url,
                headers=headers,
                json={
                    "summary": "fits",
                    "output": {"rows": ["x" * 100] * 500},
                    "stdout": "line\n" * 100,
                },
            )
            assert within.status_code == 200, within.text
            assert within.json()["status"] == "completed"
        recorded = await store.get(
            CommandExecution, manager._execution_id(started.process_id)
        )
        # The posted output lives in its artifacts, not on the record that the
        # process list and the webhook would otherwise repeat.
        assert "results_output" not in recorded.metadata
        assert "results_stdout" not in recorded.metadata
        assert recorded.metadata["results_output_artifact_id"]
        assert recorded.metadata["results_stdout_artifact_id"]
        with pytest.raises(ValueError, match="the limit is"):
            ProcessResultsRequest(output={"rows": ["x" * 100] * 1_000})

    (await scenario())


pytestmark = pytest.mark.anyio
