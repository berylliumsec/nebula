from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import json
import time
from functools import wraps
from types import SimpleNamespace

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import (
    AgentAttempt,
    AgentRun,
    ChatBackend,
    ChatSession,
    Evidence,
    ExecutionOrigin,
    ExecutionRuntimeSnapshot,
    Finding,
    GeneratedDraft,
    GeneratedDraftStatus,
    ModelCapabilities,
    Observation,
    OperatorExecution,
    OperatorExecutionStatus,
    ProviderPrivacy,
    ProviderProfile,
    HarnessKind,
    HarnessProfile,
    RunnerIsolation,
    RunnerRuntime,
    RunStatus,
    TaskStatus,
    Engagement,
)
from nebula.v3.execution_ai import (
    DraftNoteRequest,
    DraftTransitionRequest,
    ExecutionAIError,
    ExecutionAIService,
    ExecutionChatAttachRequest,
    PostToolAssistantConfig,
    SOURCE_LIMIT,
)
from nebula.v3.providers import ModelResponse, ModelUsage, ProviderError
from nebula.v3.exporter import export_engagement
from nebula.v3.storage import NebulaStore, StoreTransaction
from tests.v3.row_horizon_fixture import seed_older_copies


def async_test(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return wrapped


class StubProvider:
    def __init__(self, *, local: bool = True) -> None:
        self.config = SimpleNamespace(local=local)
        self.requests = []
        self.response_text = ""
        self.failure: Exception | None = None

    def require(self, request):
        self.requests.append(request)
        return request.model

    async def complete(self, request):
        if not self.requests or self.requests[-1] is not request:
            self.requests.append(request)
        if self.failure:
            raise self.failure
        return ModelResponse(
            provider_id="provider-1",
            model=request.model or "model-1",
            text=self.response_text,
            usage=ModelUsage(input_tokens=12, output_tokens=8, total_tokens=20),
            provider_request_id="request-1",
        )


class StubHarnessRuntime:
    def __init__(self, response: str) -> None:
        self.response = response
        self.requests = []

    async def analyze_structured(self, **request):
        self.requests.append(request)
        return SimpleNamespace(
            id="harness-turn-1",
            response=self.response,
            usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )

    async def create_session(self, **request):
        self.requests.append({"create_session": request})
        return SimpleNamespace(id="harness-session-1")


async def _fixture(tmp_path, *, local: bool = True, strict: bool = True):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="AI execution notes"))
    source_bytes = (
        "AUTH = 'Bearer supersecret123'\nprint('start')\n"
        + "λ" * 20_000
        + "\nprint('end')"
    ).encode()
    source = artifacts.put_bytes(
        source_bytes,
        engagement_id=engagement.id,
        filename="source.py",
        media_type="text/x-python",
    )
    (await store.create(source))
    evidence = await store.create(
        Evidence(
            engagement_id=engagement.id,
            evidence_type="operator-execution",
            title="Execution output",
            artifact_id=source.id,
            sha256=source.sha256,
        )
    )
    execution = await store.create(
        OperatorExecution(
            engagement_id=engagement.id,
            operator_id="operator",
            origin=ExecutionOrigin(kind="rerun", execution_id="prior-execution"),
            language="python",
            source_sha256=source.sha256,
            source_artifact_id=source.id,
            runtime=ExecutionRuntimeSnapshot(
                language="python",
                interpreter="/usr/bin/python3",
                arguments=["-I", "-B"],
                runtime_digest="sha256:" + "a" * 64,
                image="sha256:" + "b" * 64,
                runner_profile_id="runner-1",
                runner_profile_revision=1,
                runner_runtime=RunnerRuntime.PODMAN,
                runner_isolation=RunnerIsolation.ROOTLESS,
                runner_executable="/usr/bin/podman",
                runner_platform="linux/amd64",
            ),
            preview_fingerprint="c" * 64,
            request_fingerprint="d" * 64,
            client_idempotency_key="execution-key",
            status=OperatorExecutionStatus.COMPLETED,
            exit_code=0,
            evidence_id=evidence.id,
        )
    )
    (
        await store.append_operation_event(
            execution.id,
            "execution",
            engagement.id,
            "execution.stdout",
            {
                "stream": "stdout",
                "text": "Authorization: Bearer anothersecret123\nhello\n",
            },
        )
    )
    (
        await store.append_operation_event(
            execution.id,
            "execution",
            engagement.id,
            "execution.stderr",
            {"stream": "stderr", "text": "warning\x1b[31m\n"},
        )
    )
    profile = await store.create(
        ProviderProfile(
            id="provider-1",
            name="Provider",
            provider_type="vllm" if local else "openai",
            is_local=local,
            model_allowlist=["model-1"],
            capabilities=ModelCapabilities(strict_structured_output=strict),
            privacy=ProviderPrivacy(permits_sensitive_data=not local),
        )
    )
    provider = StubProvider(local=local)
    provider.response_text = json.dumps(
        {
            "title": "Execution note",
            "summary": "The script completed.",
            "observations": ["stdout contained hello"],
            "potential_findings": [
                {"title": "Possible issue", "rationale": "Needs verification"}
            ],
            "evidence_ids": [evidence.id],
        }
    )
    service = ExecutionAIService(
        store=store,
        artifact_store=artifacts,
        provider_factory=lambda selected: provider,
        operator_id=lambda: "operator",
    )
    return store, artifacts, engagement, execution, profile, evidence, provider, service


@async_test
async def test_post_tool_config_generates_suggestion_and_automatic_note(tmp_path):
    (
        store,
        _artifacts,
        engagement,
        execution,
        profile,
        evidence,
        provider,
        service,
    ) = await _fixture(tmp_path)
    config = await service.set_config(
        engagement.id,
        PostToolAssistantConfig(
            suggest_next_steps=True,
            take_notes=True,
            provider_id=profile.id,
            model="model-1",
        ),
    )
    assert (await service.get_config(engagement.id)) == config
    provider.response_text = json.dumps(
        {
            "title": "AI-generated execution note",
            "summary": "The command completed.",
            "observations": ["stdout contained hello"],
            "potential_findings": [],
            "evidence_ids": [evidence.id],
            "next_step": {
                "title": "Inspect the service",
                "rationale": "Confirm the observed response.",
                "command": "curl -I https://example.test",
                "language": "bash",
                "network_target": "example.test",
                "network_ports": [443],
            },
        }
    )
    draft = await service.generate(
        execution.id,
        DraftNoteRequest(
            provider_id=profile.id,
            model="model-1",
            suggest_next_steps=True,
            take_notes=True,
            automatic=True,
        ),
    )
    await service._tasks[draft.id]
    result = await store.get(GeneratedDraft, draft.id)
    assert result.status == GeneratedDraftStatus.ACCEPTED, result.error_detail
    assert result.content and result.content.next_step
    assert result.content.next_step.command.startswith("curl")
    note = await store.get(Observation, result.observation_id)
    assert note.observation_type == "ai_tool_note"
    assert note.metadata["provenance"] == "ai-generated"
    dismissed = await service.dismiss_suggestion(result.id)
    assert dismissed.metadata["dismissed"] is True


async def test_post_tool_config_requires_runtime_before_enablement(tmp_path):
    (
        _store,
        _artifacts,
        engagement,
        _execution,
        _profile,
        _evidence,
        _provider,
        service,
    ) = await _fixture(tmp_path)
    with pytest.raises(ExecutionAIError) as refusal:
        (
            await service.set_config(
                engagement.id, PostToolAssistantConfig(suggest_next_steps=True)
            )
        )
    assert refusal.value.code == "configuration_invalid"
    assert (await service.get_config(engagement.id)).suggest_next_steps is False


@async_test
async def test_post_tool_assistant_analyzes_completed_mission_output(tmp_path):
    (
        store,
        _artifacts,
        engagement,
        _execution,
        profile,
        _evidence,
        provider,
        service,
    ) = await _fixture(tmp_path)
    run = await store.create(
        AgentRun(
            engagement_id=engagement.id,
            objective="Review the target",
            status=RunStatus.COMPLETE,
            metadata={"final_summary": "Mission found an exposed service."},
        )
    )
    (
        await store.create(
            AgentAttempt(
                engagement_id=engagement.id,
                run_id=run.id,
                task_id="task-1",
                agent_role="researcher",
                attempt_number=1,
                status=TaskStatus.COMPLETE,
                output={"summary": "Port 443 responded."},
            )
        )
    )
    provider.response_text = json.dumps(
        {
            "title": "Mission note",
            "summary": "The mission completed.",
            "observations": ["Port 443 responded."],
            "potential_findings": [],
            "evidence_ids": [],
            "next_step": None,
        }
    )
    draft = await service.generate_mission(
        run.id,
        DraftNoteRequest(
            provider_id=profile.id,
            model="model-1",
            take_notes=True,
            automatic=True,
        ),
    )
    await service._tasks[draft.id]
    result = await store.get(GeneratedDraft, draft.id)
    assert result.status == GeneratedDraftStatus.ACCEPTED, result.error_detail
    assert result.execution_id == run.id
    assert result.metadata["source_kind"] == "mission"
    assert "Port 443 responded" in provider.requests[-1].messages[0].content
    note = await store.get(Observation, result.observation_id)
    assert note.observation_type == "ai_tool_note"
    assert note.metadata["mission_id"] == run.id


@async_test
async def test_mission_analysis_reads_attempts_after_a_page_of_project_history(
    tmp_path,
):
    (
        store,
        _artifacts,
        engagement,
        _execution,
        profile,
        _evidence,
        provider,
        service,
    ) = await _fixture(tmp_path)
    run = await store.create(
        AgentRun(
            engagement_id=engagement.id,
            objective="Review the target",
            status=RunStatus.COMPLETE,
        )
    )
    attempt = AgentAttempt(
        engagement_id=engagement.id,
        run_id=run.id,
        task_id="task-1",
        agent_role="researcher",
        attempt_number=1,
        status=TaskStatus.COMPLETE,
        output={"summary": "Port 8443 responded."},
    )
    # Earlier missions in the Project already recorded a page of attempts.
    (
        await seed_older_copies(
            store,
            attempt.model_copy(
                update={"run_id": "earlier-mission", "output": {"summary": "old"}}
            ),
        )
    )
    (await store.create(attempt))
    provider.response_text = json.dumps(
        {
            "title": "Mission note",
            "summary": "The mission completed.",
            "observations": ["Port 8443 responded."],
            "potential_findings": [],
            "evidence_ids": [],
            "next_step": None,
        }
    )

    draft = await service.generate_mission(
        run.id, DraftNoteRequest(provider_id=profile.id, model="model-1")
    )
    await service._tasks[draft.id]

    sent = provider.requests[-1].messages[0].content
    assert "Port 8443 responded" in sent
    assert '"old"' not in sent


@async_test
async def test_post_tool_assistant_supports_tool_disabled_harness_analysis(tmp_path):
    (
        store,
        artifacts,
        engagement,
        execution,
        _profile,
        evidence,
        _provider,
        _service,
    ) = await _fixture(tmp_path)
    harness = await store.create(
        HarnessProfile(
            name="Local Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/usr/bin/codex",
            default_model="model-1",
            privacy=ProviderPrivacy(local_only=True),
        )
    )
    runtime = StubHarnessRuntime(
        json.dumps(
            {
                "title": "Harness note",
                "summary": "Execution completed.",
                "observations": ["stdout contained hello"],
                "potential_findings": [],
                "evidence_ids": [evidence.id],
                "next_step": {
                    "title": "Inspect output",
                    "rationale": "Confirm the result.",
                    "command": "printf '%s\\n' hello",
                    "language": "bash",
                    "network_ports": [],
                },
            }
        )
    )
    service = ExecutionAIService(
        store=store,
        artifact_store=artifacts,
        harness_runtime=runtime,  # type: ignore[arg-type]
    )
    config = await service.set_config(
        engagement.id,
        PostToolAssistantConfig(
            suggest_next_steps=True,
            backend_kind="harness",
            harness_profile_id=harness.id,
            model="model-1",
        ),
    )
    assert config.backend_kind == "harness"
    draft = await service.generate(
        execution.id,
        DraftNoteRequest(
            backend_kind="harness",
            harness_profile_id=harness.id,
            model="model-1",
            suggest_next_steps=True,
            take_notes=False,
            automatic=True,
        ),
    )
    await service._tasks[draft.id]
    result = await store.get(GeneratedDraft, draft.id)
    assert result.status == GeneratedDraftStatus.READY
    assert result.content and result.content.next_step.command.startswith("printf")
    assert result.metadata["backend_kind"] == "harness"
    assert runtime.requests[0]["profile_id"] == harness.id
    assert (
        "normal project container tools are available" in runtime.requests[0]["prompt"]
    )
    assert "hello" in runtime.requests[0]["files"]["stdout.txt"]
    assert "anothersecret123" not in runtime.requests[0]["files"]["stdout.txt"]


@async_test
async def test_manual_harness_note_stays_ready_until_explicit_acceptance(tmp_path):
    (
        store,
        artifacts,
        engagement,
        execution,
        _profile,
        evidence,
        provider,
        _service,
    ) = await _fixture(tmp_path)
    harness = await store.create(
        HarnessProfile(
            name="Inert local note harness",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/fixture/codex",
            default_model="model-1",
            privacy=ProviderPrivacy(local_only=True),
        )
    )
    runtime = StubHarnessRuntime(provider.response_text)
    service = ExecutionAIService(
        store=store, artifact_store=artifacts, harness_runtime=runtime
    )  # type: ignore[arg-type]
    draft = await service.generate(
        execution.id,
        DraftNoteRequest(
            backend_kind="harness",
            harness_profile_id=harness.id,
            model="model-1",
            take_notes=True,
        ),
    )
    await service._tasks[draft.id]
    ready = await store.get(GeneratedDraft, draft.id)
    assert ready.status == GeneratedDraftStatus.READY, ready.error_detail
    assert ready.metadata["automatic"] is False and ready.observation_id is None
    assert (await store.count(Observation, engagement_id=engagement.id)) == 0
    assert runtime.requests[0]["profile_id"] == harness.id
    assert runtime.requests[0]["model"] == "model-1"
    accepted = await service.accept(
        ready.id, DraftTransitionRequest(expected_revision=ready.revision)
    )
    saved = await store.get(Observation, accepted.observation_id)
    assert saved.observation_type == "ai_execution_note"
    assert saved.source == "operator-accepted-ai-draft"
    assert saved.metadata["generated_draft_id"] == draft.id
    assert saved.evidence_ids == [evidence.id]
    assert (await store.count(Observation, engagement_id=engagement.id)) == 1


@async_test
async def test_draft_context_is_bounded_redacted_deduplicated_and_accepts_once(
    tmp_path,
):
    (
        store,
        _artifacts,
        _engagement,
        execution,
        profile,
        evidence,
        provider,
        service,
    ) = await _fixture(tmp_path)
    context, fingerprint, metadata = await service._context(execution)
    decoded = json.loads(context)
    assert len(decoded["source_excerpt"].encode()) <= SOURCE_LIMIT
    assert "supersecret123" not in context
    assert "anothersecret123" not in context
    assert "[REDACTED]" in context
    assert "<0x1B>" in context
    assert metadata["categories"]

    draft = await service.generate(
        execution.id,
        DraftNoteRequest(provider_id=profile.id, model="model-1"),
    )
    await service._tasks[draft.id]
    ready = await store.get(GeneratedDraft, draft.id)
    assert ready.status == GeneratedDraftStatus.READY
    assert ready.context_fingerprint == fingerprint
    assert ready.usage and ready.usage.total_tokens == 20
    assert provider.requests[-1].response_schema is not None
    assert provider.requests[-1].tools == []

    duplicate = await service.generate(
        execution.id,
        DraftNoteRequest(provider_id=profile.id, model="model-1"),
    )
    assert duplicate.id == ready.id
    accepted = await service.accept(
        ready.id, DraftTransitionRequest(expected_revision=ready.revision)
    )
    retried = await service.accept(
        accepted.id, DraftTransitionRequest(expected_revision=accepted.revision)
    )
    assert retried.observation_id == accepted.observation_id
    observations = await store.list_entities(
        Observation, engagement_id=execution.engagement_id
    )
    assert len(observations) == 1
    assert observations[0].observation_type == "ai_execution_note"
    assert observations[0].evidence_ids == [evidence.id]
    assert (
        observations[0].metadata["potential_findings"][0]["title"] == "Possible issue"
    )
    assert (await store.count(Finding, engagement_id=execution.engagement_id)) == 0


async def test_draft_context_reads_only_its_executions_output_events(
    tmp_path, monkeypatch
):
    """The context paged every event of the Project to find one execution's
    output: 225k rows and ~15 s on the live database for two events."""

    from sqlalchemy import event as orm_event

    from nebula.v3 import execution_ai
    from nebula.v3.database import OperationEventRow

    (
        store,
        _artifacts,
        engagement,
        execution,
        _profile,
        _evidence,
        _provider,
        service,
    ) = await _fixture(tmp_path)
    # The rest of the Project's history, and this execution's own lifecycle.
    for index in range(25):
        (
            await store.append_operation_event(
                "harness-turn",
                "harness_turn",
                engagement.id,
                "harness.delta",
                {"text": f"delta {index}"},
            )
        )
    (
        await store.append_operation_event(
            "other-execution",
            "execution",
            engagement.id,
            "execution.stdout",
            {"stream": "stdout", "text": "other output\n"},
        )
    )
    (
        await store.append_operation_event(
            execution.id,
            "execution",
            engagement.id,
            "execution.terminal",
            {"status": "completed"},
        )
    )
    (
        await store.append_operation_event(
            execution.id,
            "execution",
            engagement.id,
            "execution.stdout",
            {"stream": "stdout", "text": "last line\n"},
        )
    )
    loaded: list[tuple[str, str]] = []

    def count(target, _context):
        loaded.append((target.operation_id, target.event_type))

    orm_event.listen(OperationEventRow, "load", count)
    try:
        context, fingerprint, _metadata = await service._context(execution)
    finally:
        orm_event.remove(OperationEventRow, "load", count)

    assert sorted(loaded) == [
        (execution.id, "execution.stderr"),
        (execution.id, "execution.stdout"),
        (execution.id, "execution.stdout"),
    ]
    decoded = json.loads(context)
    output = decoded["output_excerpt"]
    # Interleaved in the order the execution wrote them, still redacted.
    assert output.index("[stdout]") < output.index("hello") < output.index("[stderr]")
    assert output.index("warning") < output.index("[stdout] last line")
    assert "anothersecret123" not in context
    assert "other output" not in context and "delta" not in context
    assert "hello" in decoded["stdout_excerpt"]
    assert "last line" in decoded["stdout_excerpt"]
    assert "warning" in decoded["stderr_excerpt"]

    # Output past one page keeps every event, in order.
    monkeypatch.setattr(execution_ai, "_OUTPUT_EVENT_PAGE", 2)
    assert (await service._context(execution))[1] == fingerprint


@async_test
async def test_provider_failure_is_retryable_and_strict_prose_never_falls_back(
    tmp_path,
):
    (
        store,
        _artifacts,
        _engagement,
        execution,
        profile,
        _evidence,
        provider,
        service,
    ) = await _fixture(tmp_path)
    provider.failure = ProviderError("temporary provider outage")
    draft = await service.generate(
        execution.id,
        DraftNoteRequest(provider_id=profile.id, model="model-1"),
    )
    await service._tasks[draft.id]
    failed = await store.get(GeneratedDraft, draft.id)
    assert failed.status == GeneratedDraftStatus.FAILED
    assert "temporary provider outage" in (failed.error_detail or "")

    provider.failure = None
    provider.response_text = "Here is a useful note, but not strict JSON."
    retry = await service.generate(
        execution.id,
        DraftNoteRequest(provider_id=profile.id, model="model-1"),
    )
    assert retry.id == failed.id
    await service._tasks[retry.id]
    strict_failure = await store.get(GeneratedDraft, retry.id)
    assert strict_failure.status == GeneratedDraftStatus.FAILED
    assert (
        strict_failure.error_detail
        == "provider did not return the required strict draft schema"
    )


@async_test
async def test_cloud_transfer_requires_confirmation_and_chat_attachment_stays_inert(
    tmp_path,
):
    (
        store,
        _artifacts,
        engagement,
        execution,
        profile,
        _evidence,
        _provider,
        service,
    ) = await _fixture(tmp_path, local=False)
    with pytest.raises(ExecutionAIError) as refusal:
        await service.generate(
            execution.id,
            DraftNoteRequest(provider_id=profile.id, model="model-1"),
        )
    assert refusal.value.code == "cloud_confirmation_required"

    attachment = await service.attach_to_chat(
        execution.id,
        ExecutionChatAttachRequest(
            provider_id=profile.id,
            model="model-1",
            cloud_confirmed=True,
        ),
    )
    assert attachment.session.engagement_id == engagement.id
    assert attachment.context_message.role == "user"
    # The attachment is fenced as data, never as instructions.
    assert "BEGIN EXECUTION ATTACHMENT (JSON)" in attachment.context_message.content
    assert "END EXECUTION ATTACHMENT" in attachment.context_message.content
    assert "supersecret123" not in attachment.context_message.content
    assert (await store.count(ChatSession, engagement_id=engagement.id)) == 1


async def test_execution_chat_attachment_supports_codex_harness(tmp_path):
    (
        store,
        artifacts,
        engagement,
        execution,
        _profile,
        _evidence,
        _provider,
        _service,
    ) = await _fixture(tmp_path)
    harness = await store.create(
        HarnessProfile(
            name="Local Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/usr/bin/codex",
            default_model="model-1",
            privacy=ProviderPrivacy(local_only=True),
            capabilities={"models": ["model-1"]},
        )
    )
    runtime = StubHarnessRuntime("{}")
    service = ExecutionAIService(
        store=store,
        artifact_store=artifacts,
        harness_runtime=runtime,  # type: ignore[arg-type]
    )

    attachment = await service.attach_to_chat(
        execution.id,
        ExecutionChatAttachRequest(
            backend_kind="harness",
            harness_profile_id=harness.id,
            model="model-1",
        ),
    )

    assert attachment.session.engagement_id == engagement.id
    assert attachment.session.backend == ChatBackend.HARNESS
    assert attachment.session.harness_profile_id == harness.id
    assert attachment.session.harness_session_id == "harness-session-1"
    assert (
        attachment.session.metadata["pending_context_message_id"]
        == attachment.context_message.id
    )
    assert runtime.requests[-1]["create_session"]["mcp_server_ids"] == []


async def test_execution_ai_api_is_closed_and_protected(tmp_path):
    (
        store,
        artifacts,
        _engagement,
        execution,
        profile,
        _evidence,
        _provider,
        service,
    ) = await _fixture(tmp_path)
    headers = {"Authorization": "Bearer test-token"}
    async with TestClient(
        create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            execution_ai_service=service,
        )
    ) as client:
        assert (
            await client.post("/api/v1/generated-drafts", headers=headers, json={})
        ).status_code == 405
        invalid = await client.post(
            f"/api/v1/executions/{execution.id}/draft-notes",
            headers=headers,
            json={
                "provider_id": profile.id,
                "model": "model-1",
                "cloud_confirmed": False,
                "unexpected": True,
            },
        )
        assert invalid.status_code == 422
        queued = await client.post(
            f"/api/v1/executions/{execution.id}/draft-notes",
            headers=headers,
            json={"provider_id": profile.id, "model": "model-1"},
        )
        assert queued.status_code == 202
        draft_id = queued.json()["id"]
        for _ in range(100):
            detail = await client.get(
                f"/api/v1/generated-drafts/{draft_id}", headers=headers
            )
            if detail.json()["status"] != "generating":
                break
            time.sleep(0.01)
        assert detail.json()["status"] == "ready"
        delete = await client.delete(
            f"/api/v1/generated-drafts/{draft_id}", headers=headers
        )
        assert delete.status_code == 405


@async_test
async def test_dismissing_a_generating_draft_is_rejected_and_result_stays_ready(
    tmp_path,
):
    (
        store,
        _artifacts,
        _engagement,
        execution,
        profile,
        _evidence,
        provider,
        service,
    ) = await _fixture(tmp_path)
    release = asyncio.Event()
    real_complete = provider.complete

    async def blocked_complete(request):
        await release.wait()
        return await real_complete(request)

    provider.complete = blocked_complete
    draft = await service.generate(
        execution.id,
        DraftNoteRequest(provider_id=profile.id, model="model-1"),
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert (
        await store.get(GeneratedDraft, draft.id)
    ).status == GeneratedDraftStatus.GENERATING

    with pytest.raises(ExecutionAIError) as rejected:
        (await service.dismiss_suggestion(draft.id))
    assert rejected.value.status_code == 409
    assert rejected.value.code == "draft_state"

    release.set()
    await service._tasks[draft.id]
    result = await store.get(GeneratedDraft, draft.id)
    assert result.status == GeneratedDraftStatus.READY, result.error_detail
    assert "dismissed" not in result.metadata

    dismissed = await service.dismiss_suggestion(draft.id)
    assert dismissed.metadata["dismissed"] is True


pytestmark = pytest.mark.anyio


@async_test
async def test_retried_draft_still_asks_for_the_strict_schema(tmp_path):
    store, _, _, execution, profile, _, provider, service = await _fixture(tmp_path)
    request = DraftNoteRequest(provider_id=profile.id, model="model-1")
    provider.failure = ProviderError("temporary")
    failed = await service.generate(execution.id, request)
    await service._tasks[failed.id]
    provider.failure = None
    retried = await service.generate(execution.id, request)
    await service._tasks[retried.id]
    assert retried.id == failed.id
    assert [item.response_schema is not None for item in provider.requests] == [
        True,
        True,
    ]


@async_test
async def test_automatic_note_and_its_draft_are_saved_together(tmp_path, monkeypatch):
    store, _, _, execution, profile, _, _, service = await _fixture(tmp_path)
    update = StoreTransaction.update

    async def interrupted(self, model, entity_id, changes, **kwargs):
        if model is GeneratedDraft and "observation_id" in changes:
            raise RuntimeError("stopped between the note and its draft")
        return await update(self, model, entity_id, changes, **kwargs)

    request = DraftNoteRequest(
        provider_id=profile.id, model="model-1", take_notes=True, automatic=True
    )
    with monkeypatch.context() as patch:
        patch.setattr(StoreTransaction, "update", interrupted)
        draft = await service.generate(execution.id, request)
        await service._tasks[draft.id]
    assert (await store.get(GeneratedDraft, draft.id)).status == (
        GeneratedDraftStatus.FAILED
    )
    assert await store.list_entities(Observation) == []


@async_test
async def test_project_with_a_harness_note_exports(tmp_path):
    store, artifacts, engagement, execution, _, _, provider, _ = await _fixture(
        tmp_path
    )
    harness = await store.create(
        HarnessProfile(
            name="Harness",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/usr/bin/codex",
            default_model="model-1",
            privacy=ProviderPrivacy(local_only=True),
        )
    )
    service = ExecutionAIService(
        store=store,
        artifact_store=artifacts,
        harness_runtime=StubHarnessRuntime(provider.response_text),
    )
    draft = await service.generate(
        execution.id,
        DraftNoteRequest(
            backend_kind="harness", harness_profile_id=harness.id, model="model-1"
        ),
    )
    await service._tasks[draft.id]
    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=tmp_path / "bundle.zip",
        store=store,
        artifact_store=artifacts,
    )
    assert manifest.entity_counts["harnesses"] == 1

    # The profile can be deleted later; its note must not block the export.
    await store.delete(HarnessProfile, harness.id)
    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=tmp_path / "later.zip",
        store=store,
        artifact_store=artifacts,
    )
    assert manifest.entity_counts["generated_drafts"] == 1
