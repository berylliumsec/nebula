"""Explicit, redacted AI workflows for operator executions."""

from __future__ import annotations

from .runtime_holds import routable
from .async_utils import MaybeAsync

from .async_utils import async_done_callback, call_async

from .diagnostics import (
    create_diagnostic_task,
    gather_diagnostic,
    record_caught_exception,
)

import asyncio
import hashlib
import json
from collections.abc import Callable
from typing import Any, Literal

from pydantic import Field

from .artifacts import ArtifactStore
from .domain import (
    AgentAttempt,
    AgentRun,
    Artifact,
    ChatBackend,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatTokenUsage,
    Engagement,
    GeneratedDraft,
    GeneratedDraftContent,
    GeneratedDraftStatus,
    NebulaModel,
    Observation,
    OperatorExecution,
    ProviderProfile,
    RunStatus,
    HarnessProfile,
    ScopePolicy,
)
from .harnesses import HarnessRuntimeService
from .privacy import ProviderPrivacyViolation, validate_engagement_provider_privacy
from .providers import (
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ProviderError,
    provider_from_profile,
)
from .redaction import redacted_display
from .storage import NebulaStore, revision_conflict

PROMPT_VERSION = "post-tool-analysis/v1"
SOURCE_LIMIT = 32 * 1024
OUTPUT_LIMIT = 64 * 1024
_OUTPUT_EVENT_PAGE = 10_000


def _json_object(text: str) -> str:
    clean = text.strip()
    if clean.startswith("```"):
        clean = clean.removeprefix("```json").removeprefix("```")
        clean = clean.removesuffix("```").strip()
    start, end = clean.find("{"), clean.rfind("}")
    if start < 0 or end < start:
        raise ExecutionAIError(
            "structured_response_invalid",
            "harness did not return the required draft JSON",
            status_code=502,
        )
    return clean[start : end + 1]


class ExecutionAIError(RuntimeError):
    def __init__(self, code: str, detail: str, *, status_code: int = 409) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code


class DraftNoteRequest(NebulaModel):
    backend_kind: Literal["provider", "harness"] = "provider"
    provider_id: str | None = Field(default=None, max_length=200)
    harness_profile_id: str | None = Field(default=None, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    cloud_confirmed: bool = False
    suggest_next_steps: bool = False
    take_notes: bool = True
    automatic: bool = False


class PostToolAssistantConfig(NebulaModel):
    suggest_next_steps: bool = False
    take_notes: bool = False
    provider_id: str | None = Field(default=None, max_length=200)
    backend_kind: Literal["provider", "harness"] = "provider"
    harness_profile_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=500)
    cloud_confirmed: bool = False


class PostToolAssistantRead(PostToolAssistantConfig):
    revision: int = Field(ge=1)


class PostToolAssistantRequest(PostToolAssistantConfig):
    expected_revision: int | None = Field(default=None, ge=1)


class DraftEditRequest(NebulaModel):
    content: GeneratedDraftContent
    expected_revision: int = Field(ge=1)


class DraftTransitionRequest(NebulaModel):
    expected_revision: int = Field(ge=1)


class ExecutionChatAttachRequest(NebulaModel):
    backend_kind: Literal["provider", "harness"] = "provider"
    provider_id: str | None = Field(default=None, max_length=200)
    harness_profile_id: str | None = Field(default=None, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    cloud_confirmed: bool = False


class ExecutionChatAttachment(NebulaModel):
    session: ChatSession
    context_message: ChatMessage
    context_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    categories: list[str]


class ExecutionAIService:
    def __init__(
        self,
        *,
        store: NebulaStore,
        artifact_store: ArtifactStore,
        provider_factory: Callable[
            [ProviderProfile], ModelProvider
        ] = provider_from_profile,
        operator_id: (MaybeAsync[[], str] | None) = None,
        harness_runtime: HarnessRuntimeService | None = None,
    ) -> None:
        self.store = store
        self.artifact_store = artifact_store
        self.provider_factory = provider_factory
        self.operator_id = operator_id or (lambda: "system")
        self.harness_runtime = harness_runtime
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()
        self._shutting_down = False

    async def startup(self) -> None:
        # Only readable records: one unreadable row must not keep Core from
        # starting and settling the others.
        async for draft in self.store.iter_readable_entities(
            GeneratedDraft, {"status": GeneratedDraftStatus.GENERATING.value}
        ):
            failed = await self.store.update(
                GeneratedDraft,
                draft.id,
                {
                    "status": GeneratedDraftStatus.FAILED,
                    "error_detail": "Core restarted while generating the note; retry is safe",
                },
                expected_revision=draft.revision,
            )
            (
                await self._event(
                    failed, "generated_draft.failed", {"reason": "interrupted"}
                )
            )

    async def shutdown(self) -> None:
        self._shutting_down = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await gather_diagnostic(
                *tasks,
                feature="executions",
                event_code="executions.draft.shutdown_failed",
                failure_message="An execution draft task failed during shutdown.",
                stage="shutdown",
            )
        self._tasks.clear()

    async def generate(
        self, execution_id: str, request: DraftNoteRequest
    ) -> GeneratedDraft:
        async with self._lock:
            provider: ModelProvider | None = None
            if request.backend_kind == "harness":
                execution, backend_id = await self._harness_context(
                    execution_id,
                    harness_profile_id=request.harness_profile_id,
                    model=request.model,
                    cloud_confirmed=request.cloud_confirmed,
                )
            else:
                if not request.provider_id:
                    raise ExecutionAIError(
                        "configuration_invalid", "provider is required"
                    )
                execution, profile, provider = await self._provider_context(
                    execution_id,
                    provider_id=request.provider_id,
                    model=request.model,
                    cloud_confirmed=request.cloud_confirmed,
                    require_structured=False,
                )
                backend_id = profile.id
            context, fingerprint, metadata = await self._context(execution)
            existing = await self._deduplicated(
                execution,
                backend_id,
                request.model,
                fingerprint,
                automatic=request.automatic,
                suggest_next_steps=request.suggest_next_steps,
                take_notes=request.take_notes,
            )
            if existing is not None and existing.status != GeneratedDraftStatus.FAILED:
                return existing
            if existing is None:
                draft = GeneratedDraft(
                    engagement_id=execution.engagement_id,
                    execution_id=execution.id,
                    provider_profile_id=backend_id,
                    model=request.model,
                    prompt_version=PROMPT_VERSION,
                    context_fingerprint=fingerprint,
                    metadata={
                        **metadata,
                        "backend_kind": request.backend_kind,
                        "strict_structured_output": bool(
                            provider and profile.capabilities.strict_structured_output
                        ),
                        "suggest_next_steps": request.suggest_next_steps,
                        "take_notes": request.take_notes,
                        "automatic": request.automatic,
                    },
                )
                (await self.store.create(draft))
            else:
                draft = await self.store.update(
                    GeneratedDraft,
                    existing.id,
                    {
                        "status": GeneratedDraftStatus.GENERATING,
                        "content": None,
                        "provider_request_id": None,
                        "usage": None,
                        "error_detail": None,
                        "metadata": {
                            **metadata,
                            "backend_kind": request.backend_kind,
                            "suggest_next_steps": request.suggest_next_steps,
                            "take_notes": request.take_notes,
                            "automatic": request.automatic,
                        },
                    },
                    expected_revision=existing.revision,
                )
            (
                await self._event(
                    draft,
                    "generated_draft.generating",
                    {
                        "provider_profile_id": backend_id,
                        "model": request.model,
                        "context_fingerprint": fingerprint,
                    },
                )
            )
            task = create_diagnostic_task(
                self._generate_harness(draft.id, context)
                if request.backend_kind == "harness"
                else self._generate(draft.id, provider, context),  # type: ignore[arg-type]
                feature="executions",
                event_code="executions.note_draft",
                failure_message="The execution-note draft task stopped unexpectedly.",
                name=f"execution-note-{draft.id}",
            )
            self._tasks[draft.id] = task
            task.add_done_callback(
                async_done_callback(lambda _task: self._tasks.pop(draft.id, None))
            )
            return draft

    async def generate_mission(
        self, run_id: str, request: DraftNoteRequest
    ) -> GeneratedDraft:
        """Generate the same opt-in follow-up from a completed Mission result."""
        async with self._lock:
            run = await self.store.get(AgentRun, run_id)
            if run.status not in {
                RunStatus.COMPLETE,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            }:
                raise ExecutionAIError(
                    "mission_not_terminal",
                    "mission output can only be analyzed after the mission finishes",
                )
            provider: ModelProvider | None = None
            if request.backend_kind == "harness":
                backend_id = await self._validate_harness_backend(
                    engagement_id=run.engagement_id,
                    harness_profile_id=request.harness_profile_id,
                    model=request.model,
                    cloud_confirmed=request.cloud_confirmed,
                )
                strict_structured_output = False
            else:
                if not request.provider_id:
                    raise ExecutionAIError(
                        "configuration_invalid", "provider is required"
                    )
                profile, provider = await self._validate_provider_backend(
                    engagement_id=run.engagement_id,
                    provider_id=request.provider_id,
                    model=request.model,
                    cloud_confirmed=request.cloud_confirmed,
                )
                backend_id = profile.id
                strict_structured_output = profile.capabilities.strict_structured_output
            context, fingerprint, metadata = await self._mission_context(run)
            existing = next(
                (
                    item
                    for item in (await self._all_drafts())
                    if item.execution_id == run.id
                    and item.provider_profile_id == backend_id
                    and item.model == request.model
                    and item.context_fingerprint == fingerprint
                    and item.metadata.get("source_kind") == "mission"
                    and item.metadata.get("automatic") == request.automatic
                    and item.metadata.get("suggest_next_steps")
                    == request.suggest_next_steps
                    and item.metadata.get("take_notes") == request.take_notes
                ),
                None,
            )
            if existing is not None and existing.status != GeneratedDraftStatus.FAILED:
                return existing
            draft_metadata = {
                **metadata,
                "backend_kind": request.backend_kind,
                "strict_structured_output": strict_structured_output,
                "suggest_next_steps": request.suggest_next_steps,
                "take_notes": request.take_notes,
                "automatic": request.automatic,
            }
            if existing is None:
                draft = await self.store.create(
                    GeneratedDraft(
                        engagement_id=run.engagement_id,
                        execution_id=run.id,
                        provider_profile_id=backend_id,
                        model=request.model,
                        prompt_version=PROMPT_VERSION,
                        context_fingerprint=fingerprint,
                        metadata=draft_metadata,
                    )
                )
            else:
                draft = await self.store.update(
                    GeneratedDraft,
                    existing.id,
                    {
                        "status": GeneratedDraftStatus.GENERATING,
                        "content": None,
                        "provider_request_id": None,
                        "usage": None,
                        "error_detail": None,
                        "metadata": draft_metadata,
                    },
                    expected_revision=existing.revision,
                )
            (
                await self._event(
                    draft,
                    "generated_draft.generating",
                    {
                        "provider_profile_id": backend_id,
                        "model": request.model,
                        "context_fingerprint": fingerprint,
                        "source_kind": "mission",
                    },
                )
            )
            task = create_diagnostic_task(
                self._generate_harness(draft.id, context)
                if request.backend_kind == "harness"
                else self._generate(draft.id, provider, context),  # type: ignore[arg-type]
                feature="executions",
                event_code="executions.mission_note_draft",
                failure_message="The mission-note draft task stopped unexpectedly.",
                name=f"mission-note-{draft.id}",
            )
            self._tasks[draft.id] = task
            task.add_done_callback(
                async_done_callback(lambda _task: self._tasks.pop(draft.id, None))
            )
            return draft

    async def get_config(self, engagement_id: str) -> PostToolAssistantConfig:
        return PostToolAssistantConfig.model_validate(
            (await self.read_config(engagement_id)).model_dump(exclude={"revision"})
        )

    async def read_config(self, engagement_id: str) -> PostToolAssistantRead:
        engagement = await self.store.get(Engagement, engagement_id)
        value = engagement.metadata.get("post_tool_assistant", {})
        config = PostToolAssistantConfig.model_validate(
            value if isinstance(value, dict) else {}
        )
        return PostToolAssistantRead(
            **config.model_dump(), revision=engagement.revision
        )

    async def set_config(
        self,
        engagement_id: str,
        config: PostToolAssistantConfig,
        *,
        expected_revision: int | None = None,
    ) -> PostToolAssistantConfig:
        engagement = await self.store.get(Engagement, engagement_id)
        if config.suggest_next_steps or config.take_notes:
            identity = (
                config.harness_profile_id
                if config.backend_kind == "harness"
                else config.provider_id
            )
            if not identity or not config.model:
                raise ExecutionAIError(
                    "configuration_invalid",
                    "enabled post-tool assistance requires a backend and model",
                )
        metadata = {
            **engagement.metadata,
            "post_tool_assistant": config.model_dump(mode="json"),
        }
        (
            await self.store.update(
                Engagement,
                engagement.id,
                {"metadata": metadata},
                expected_revision=expected_revision or engagement.revision,
            )
        )
        return config

    async def list_results(self, engagement_id: str) -> list[GeneratedDraft]:
        return sorted(
            [
                item
                for item in (await self._all_drafts())
                if item.engagement_id == engagement_id
                and item.prompt_version == PROMPT_VERSION
            ],
            key=lambda item: item.created_at,
            reverse=True,
        )

    async def dismiss_suggestion(self, draft_id: str) -> GeneratedDraft:
        draft = await self.store.get(GeneratedDraft, draft_id)
        if draft.status not in {
            GeneratedDraftStatus.READY,
            GeneratedDraftStatus.ACCEPTED,
        }:
            # Bumping the revision of a GENERATING draft makes the provider's
            # READY update conflict and records a spurious FAILED result.
            raise ExecutionAIError(
                "draft_state",
                "only a ready or accepted suggestion can be dismissed "
                f"(draft is {draft.status.value})",
            )
        updated = await self.store.update(
            GeneratedDraft,
            draft.id,
            {
                "metadata": {
                    **draft.metadata,
                    "dismissed": True,
                    "dismissed_by": (await call_async(self.operator_id)),
                }
            },
            expected_revision=draft.revision,
        )
        (await self._event(updated, "generated_draft.suggestion_dismissed", {}))
        return updated

    async def edit(self, draft_id: str, request: DraftEditRequest) -> GeneratedDraft:
        draft = await self.store.get(GeneratedDraft, draft_id)
        if draft.status != GeneratedDraftStatus.READY:
            raise ExecutionAIError("draft_state", "only a ready draft can be edited")
        (await self._validate_evidence(draft, request.content))
        updated = await self.store.update(
            GeneratedDraft,
            draft.id,
            {"content": request.content},
            expected_revision=request.expected_revision,
        )
        (await self._event(updated, "generated_draft.edited", {}))
        return updated

    async def accept(
        self, draft_id: str, request: DraftTransitionRequest
    ) -> GeneratedDraft:
        draft = await self.store.get(GeneratedDraft, draft_id)
        if draft.status == GeneratedDraftStatus.ACCEPTED:
            return draft
        if draft.status != GeneratedDraftStatus.READY or draft.content is None:
            raise ExecutionAIError("draft_state", "only a ready draft can be accepted")
        if draft.revision != request.expected_revision:
            raise revision_conflict(
                GeneratedDraft.entity_kind,
                draft.id,
                request.expected_revision,
                draft.revision,
            )
        (await self._validate_evidence(draft, draft.content))
        operator = await call_async(self.operator_id)
        observation = Observation(
            engagement_id=draft.engagement_id,
            observation_type="ai_execution_note",
            title=draft.content.title,
            body=_observation_body(draft.content),
            evidence_ids=draft.content.evidence_ids,
            source="operator-accepted-ai-draft",
            metadata={
                "execution_id": draft.execution_id,
                "generated_draft_id": draft.id,
                "provider_profile_id": draft.provider_profile_id,
                "model": draft.model,
                "prompt_version": draft.prompt_version,
                "context_fingerprint": draft.context_fingerprint,
                "provider_request_id": draft.provider_request_id,
                "accepted_by": operator,
                "potential_findings": [
                    item.model_dump(mode="json")
                    for item in draft.content.potential_findings
                ],
                "provenance": "ai-generated/operator-edited/operator-accepted",
            },
        )
        async with self.store.transaction() as transaction:
            (await transaction.add(observation))
            updated = await transaction.update(
                GeneratedDraft,
                draft.id,
                {
                    "status": GeneratedDraftStatus.ACCEPTED,
                    "observation_id": observation.id,
                    "error_detail": None,
                },
                expected_revision=draft.revision,
            )
        (
            await self._event(
                updated,
                "generated_draft.accepted",
                {"observation_id": observation.id, "accepted_by": operator},
            )
        )
        return updated

    async def reject(
        self, draft_id: str, request: DraftTransitionRequest
    ) -> GeneratedDraft:
        draft = await self.store.get(GeneratedDraft, draft_id)
        if draft.status == GeneratedDraftStatus.REJECTED:
            return draft
        if draft.status != GeneratedDraftStatus.READY:
            raise ExecutionAIError("draft_state", "only a ready draft can be rejected")
        updated = await self.store.update(
            GeneratedDraft,
            draft.id,
            {"status": GeneratedDraftStatus.REJECTED},
            expected_revision=request.expected_revision,
        )
        (
            await self._event(
                updated,
                "generated_draft.rejected",
                {"rejected_by": (await call_async(self.operator_id))},
            )
        )
        return updated

    async def attach_to_chat(
        self, execution_id: str, request: ExecutionChatAttachRequest
    ) -> ExecutionChatAttachment:
        harness_session_id: str | None = None
        if request.backend_kind == "harness":
            if request.provider_id:
                raise ExecutionAIError(
                    "configuration_invalid",
                    "harness chat attachment requires no provider_id",
                    status_code=422,
                )
            execution, backend_id = await self._harness_context(
                execution_id,
                harness_profile_id=request.harness_profile_id,
                model=request.model,
                cloud_confirmed=request.cloud_confirmed,
            )
            assert self.harness_runtime is not None
            harness_session = await self.harness_runtime.create_session(
                engagement_id=execution.engagement_id,
                profile_id=backend_id,
                model=request.model,
                mcp_server_ids=[],
            )
            harness_session_id = harness_session.id
        else:
            if not request.provider_id or request.harness_profile_id:
                raise ExecutionAIError(
                    "configuration_invalid",
                    "provider chat attachment requires provider_id and no harness_profile_id",
                    status_code=422,
                )
            execution, profile, _provider = await self._provider_context(
                execution_id,
                provider_id=request.provider_id,
                model=request.model,
                cloud_confirmed=request.cloud_confirmed,
                require_structured=False,
            )
            backend_id = profile.id
        context, fingerprint, metadata = await self._context(execution)
        session = ChatSession(
            engagement_id=execution.engagement_id,
            title=f"Discuss execution {execution.id[:8]}",
            backend=(
                ChatBackend.HARNESS
                if request.backend_kind == "harness"
                else ChatBackend.PROVIDER
            ),
            provider_profile_id=(
                backend_id if request.backend_kind == "provider" else None
            ),
            harness_profile_id=(
                backend_id if request.backend_kind == "harness" else None
            ),
            harness_session_id=harness_session_id,
            model=request.model,
            metadata={
                "message_count": 1,
                "last_sequence": 1,
                "execution_id": execution.id,
                "context_fingerprint": fingerprint,
            },
        )
        message = ChatMessage(
            engagement_id=execution.engagement_id,
            session_id=session.id,
            sequence=1,
            role=ChatRole.USER,
            content=(
                "BEGIN EXECUTION ATTACHMENT (JSON)\n"
                f"{context}\n"
                "END EXECUTION ATTACHMENT"
            ),
            metadata={
                "kind": "execution_context_attachment",
                "execution_id": execution.id,
                "context_fingerprint": fingerprint,
                "categories": metadata["categories"],
            },
        )
        if request.backend_kind == "harness":
            session = session.model_copy(
                update={
                    "metadata": {
                        **session.metadata,
                        "pending_context_message_id": message.id,
                    }
                }
            )
        (await self.store.create_many([session, message]))
        (
            await self.store.append_operation_event(
                execution.id,
                "execution",
                execution.engagement_id,
                "execution.chat_attached",
                {"session_id": session.id, "context_fingerprint": fingerprint},
                actor_id=(await call_async(self.operator_id)),
            )
        )
        return ExecutionChatAttachment(
            session=session,
            context_message=message,
            context_fingerprint=fingerprint,
            categories=list(metadata["categories"]),
        )

    async def _generate(
        self, draft_id: str, provider: ModelProvider, context: str
    ) -> None:
        draft = await self.store.get(GeneratedDraft, draft_id)
        try:
            request = ModelRequest(
                model=draft.model,
                instructions=(
                    "Analyze the execution JSON. "
                    + (
                        "Create a concise analyst note; keep uncertainty in potential_findings. "
                        if draft.metadata.get("take_notes")
                        else "Return an empty note title of 'Next step' and no observations or findings. "
                    )
                    + (
                        "Provide one prioritized, exact next_step command that logically follows the result. "
                        if draft.metadata.get("suggest_next_steps")
                        else "Set next_step to null. "
                    )
                    + "Return the strict response schema."
                ),
                messages=[ModelMessage(role="user", content=context)],
                max_output_tokens=4096,
                temperature=0,
                response_schema=(
                    GeneratedDraftContent.model_json_schema()
                    if draft.metadata.get("strict_structured_output")
                    else None
                ),
                metadata={
                    "execution_id": draft.execution_id,
                    "generated_draft_id": draft.id,
                    "prompt_version": PROMPT_VERSION,
                },
            )
            provider.require(request)
            response = await provider.complete(request)
            if response.provider_id != draft.provider_profile_id:
                raise ProviderError(
                    "provider response identity did not match the profile"
                )
            try:
                decoded = json.loads(_json_object(response.text))
                if not isinstance(decoded, dict):
                    raise ValueError("structured response is not an object")
                content = GeneratedDraftContent.model_validate(decoded)
            except Exception as exc:
                record_caught_exception(
                    "executions",
                    "executions.execution_ai.caught_failure_001",
                    "A handled executions operation raised an exception.",
                    exc,
                    stage="execution_ai",
                )
                raise ExecutionAIError(
                    "structured_response_invalid",
                    "provider did not return the required strict draft schema",
                    status_code=502,
                ) from exc
            (await self._validate_evidence(draft, content))
            ready = await self.store.update(
                GeneratedDraft,
                draft.id,
                {
                    "status": GeneratedDraftStatus.READY,
                    "content": content,
                    "provider_request_id": response.provider_request_id,
                    "usage": ChatTokenUsage.model_validate(response.usage.model_dump()),
                    "error_detail": None,
                },
                expected_revision=draft.revision,
            )
            (
                await self._event(
                    ready,
                    "generated_draft.ready",
                    {
                        "provider_request_id": response.provider_request_id,
                        "usage": ready.usage.model_dump(mode="json")
                        if ready.usage
                        else None,
                    },
                )
            )
            if draft.metadata.get("take_notes") and draft.metadata.get("automatic"):
                observation = Observation(
                    engagement_id=draft.engagement_id,
                    observation_type="ai_tool_note",
                    title=content.title,
                    body=_observation_body(content),
                    evidence_ids=content.evidence_ids,
                    source="automatic-post-tool-analysis",
                    metadata={
                        "execution_id": draft.execution_id,
                        **(
                            {"mission_id": draft.metadata["mission_id"]}
                            if draft.metadata.get("source_kind") == "mission"
                            else {}
                        ),
                        "generated_draft_id": draft.id,
                        "provider_profile_id": draft.provider_profile_id,
                        "model": draft.model,
                        "prompt_version": draft.prompt_version,
                        "context_fingerprint": draft.context_fingerprint,
                        "provenance": "ai-generated",
                    },
                )
                (await self.store.create(observation))
                ready = await self.store.update(
                    GeneratedDraft,
                    ready.id,
                    {
                        "status": GeneratedDraftStatus.ACCEPTED,
                        "observation_id": observation.id,
                    },
                    expected_revision=ready.revision,
                )
        except asyncio.CancelledError as caught_error:
            record_caught_exception(
                "executions",
                "executions.execution_ai.caught_failure_002",
                "A handled executions operation raised an exception.",
                caught_error,
                stage="execution_ai",
            )
            current = await self.store.get(GeneratedDraft, draft_id)
            if current.status == GeneratedDraftStatus.GENERATING:
                failed = await self.store.update(
                    GeneratedDraft,
                    current.id,
                    {
                        "status": GeneratedDraftStatus.FAILED,
                        "error_detail": (
                            "Core shut down during generation; retry is safe"
                            if self._shutting_down
                            else "draft generation was cancelled; retry is safe"
                        ),
                    },
                    expected_revision=current.revision,
                )
                (
                    await self._event(
                        failed, "generated_draft.failed", {"reason": "cancelled"}
                    )
                )
            raise
        except Exception as exc:
            record_caught_exception(
                "executions",
                "executions.execution_ai.caught_failure_003",
                "A handled executions operation raised an exception.",
                exc,
                stage="execution_ai",
            )
            current = await self.store.get(GeneratedDraft, draft_id)
            if current.status == GeneratedDraftStatus.GENERATING:
                detail = (
                    exc.detail
                    if isinstance(exc, ExecutionAIError)
                    else str(exc)
                    if isinstance(exc, ProviderError)
                    else "draft generation failed; retry is safe"
                )
                failed = await self.store.update(
                    GeneratedDraft,
                    current.id,
                    {
                        "status": GeneratedDraftStatus.FAILED,
                        "error_detail": detail[:4000],
                    },
                    expected_revision=current.revision,
                )
                (
                    await self._event(
                        failed, "generated_draft.failed", {"reason": type(exc).__name__}
                    )
                )

    async def _generate_harness(self, draft_id: str, context: str) -> None:
        draft = await self.store.get(GeneratedDraft, draft_id)
        try:
            if self.harness_runtime is None:
                raise ExecutionAIError(
                    "harness_unavailable", "harness runtime is unavailable"
                )
            prompt = (
                "Analyze execution.json, source.txt, stdout.txt, and stderr.txt. "
                + (
                    "Create a concise analyst note with observations separate from hypotheses. "
                    if draft.metadata.get("take_notes")
                    else "Use title 'Next step' and return no observations or potential findings. "
                )
                + (
                    "Provide one prioritized exact next_step command. "
                    if draft.metadata.get("suggest_next_steps")
                    else "Set next_step to null. "
                )
                + "The normal project container tools are available under the configured execution and network policy. Return only one JSON object matching this JSON Schema:\n"
                + json.dumps(
                    GeneratedDraftContent.model_json_schema(), separators=(",", ":")
                )
            )
            payload = json.loads(context)
            turn = await self.harness_runtime.analyze_structured(
                engagement_id=draft.engagement_id,
                profile_id=draft.provider_profile_id,
                model=draft.model,
                prompt=prompt,
                files={
                    "execution.json": json.dumps(
                        {
                            key: value
                            for key, value in payload.items()
                            if not key.endswith("_excerpt")
                        },
                        indent=2,
                        ensure_ascii=False,
                    ),
                    "source.txt": str(payload.get("source_excerpt") or ""),
                    "stdout.txt": str(payload.get("stdout_excerpt") or ""),
                    "stderr.txt": str(payload.get("stderr_excerpt") or ""),
                },
            )
            decoded = json.loads(_json_object(turn.response or ""))
            content = GeneratedDraftContent.model_validate(decoded)
            (await self._validate_evidence(draft, content))
            ready = await self.store.update(
                GeneratedDraft,
                draft.id,
                {
                    "status": GeneratedDraftStatus.READY,
                    "content": content,
                    "provider_request_id": turn.id,
                    "usage": turn.usage,
                    "error_detail": None,
                },
                expected_revision=draft.revision,
            )
            (
                await self._event(
                    ready, "generated_draft.ready", {"harness_turn_id": turn.id}
                )
            )
            if draft.metadata.get("take_notes") and draft.metadata.get("automatic"):
                observation = Observation(
                    engagement_id=draft.engagement_id,
                    observation_type="ai_tool_note",
                    title=content.title,
                    body=_observation_body(content),
                    evidence_ids=content.evidence_ids,
                    source="automatic-post-tool-analysis",
                    metadata={
                        "execution_id": draft.execution_id,
                        "generated_draft_id": draft.id,
                        "harness_profile_id": draft.provider_profile_id,
                        "harness_turn_id": turn.id,
                        "model": draft.model,
                        "prompt_version": draft.prompt_version,
                        "context_fingerprint": draft.context_fingerprint,
                        "provenance": "ai-generated",
                    },
                )
                (await self.store.create(observation))
                (
                    await self.store.update(
                        GeneratedDraft,
                        ready.id,
                        {
                            "status": GeneratedDraftStatus.ACCEPTED,
                            "observation_id": observation.id,
                        },
                        expected_revision=ready.revision,
                    )
                )
        except asyncio.CancelledError:
            current = await self.store.get(GeneratedDraft, draft_id)
            if current.status == GeneratedDraftStatus.GENERATING:
                (
                    await self.store.update(
                        GeneratedDraft,
                        current.id,
                        {
                            "status": GeneratedDraftStatus.FAILED,
                            "error_detail": "harness analysis was cancelled; retry is safe",
                        },
                        expected_revision=current.revision,
                    )
                )
            raise
        except Exception as exc:
            record_caught_exception(
                "executions",
                "executions.execution_ai.harness_analysis_failed",
                "Harness analysis for reviewed execution output failed.",
                exc,
                stage="harness-analysis",
            )
            current = await self.store.get(GeneratedDraft, draft_id)
            if current.status == GeneratedDraftStatus.GENERATING:
                (
                    await self.store.update(
                        GeneratedDraft,
                        current.id,
                        {
                            "status": GeneratedDraftStatus.FAILED,
                            "error_detail": str(exc)[:4000],
                        },
                        expected_revision=current.revision,
                    )
                )

    async def _harness_context(
        self,
        execution_id: str,
        *,
        harness_profile_id: str | None,
        model: str,
        cloud_confirmed: bool,
    ) -> tuple[OperatorExecution, str]:
        if self.harness_runtime is None or not harness_profile_id:
            raise ExecutionAIError(
                "harness_unavailable", "an enabled harness is required", status_code=422
            )
        execution = await self.store.get(OperatorExecution, execution_id)
        engagement = await self.store.get(Engagement, execution.engagement_id)
        profile = await self.store.get(HarnessProfile, harness_profile_id)
        (
            await self._validate_harness_profile(
                engagement, profile, model=model, cloud_confirmed=cloud_confirmed
            )
        )
        return execution, profile.id

    async def _validate_harness_profile(
        self,
        engagement: Engagement,
        profile: HarnessProfile,
        *,
        model: str,
        cloud_confirmed: bool,
    ) -> None:
        if not routable(profile):
            raise ExecutionAIError("harness_unavailable", "harness profile is disabled")
        if profile.capabilities.models and model not in profile.capabilities.models:
            raise ExecutionAIError(
                "model_not_allowed",
                f"model {model!r} is not supported by the harness",
                status_code=422,
            )
        if engagement.scope_policy_id:
            scope = await self.store.get(ScopePolicy, engagement.scope_policy_id)
            if scope.local_only and not profile.privacy.local_only:
                raise ExecutionAIError(
                    "privacy_denied",
                    "engagement scope is local-only and cannot use this harness",
                )
        if not profile.privacy.local_only:
            if not profile.privacy.permits_sensitive_data:
                raise ExecutionAIError(
                    "privacy_denied",
                    "harness profile does not permit engagement data transfer",
                )
            if not cloud_confirmed:
                raise ExecutionAIError(
                    "cloud_confirmation_required",
                    "explicit confirmation is required for a remote harness",
                    status_code=428,
                )

    async def _validate_harness_backend(
        self,
        *,
        engagement_id: str,
        harness_profile_id: str | None,
        model: str,
        cloud_confirmed: bool,
    ) -> str:
        if self.harness_runtime is None or not harness_profile_id:
            raise ExecutionAIError(
                "harness_unavailable", "an enabled harness is required", status_code=422
            )
        engagement = await self.store.get(Engagement, engagement_id)
        profile = await self.store.get(HarnessProfile, harness_profile_id)
        (
            await self._validate_harness_profile(
                engagement, profile, model=model, cloud_confirmed=cloud_confirmed
            )
        )
        return profile.id

    async def _provider_context(
        self,
        execution_id: str,
        *,
        provider_id: str,
        model: str,
        cloud_confirmed: bool,
        require_structured: bool,
    ) -> tuple[OperatorExecution, ProviderProfile, ModelProvider]:
        execution = await self.store.get(OperatorExecution, execution_id)
        engagement = await self.store.get(Engagement, execution.engagement_id)
        profile = await self.store.get(ProviderProfile, provider_id)
        if not routable(profile):
            raise ExecutionAIError(
                "provider_unavailable", "provider profile is disabled"
            )
        if require_structured and not profile.capabilities.strict_structured_output:
            raise ExecutionAIError(
                "structured_output_required",
                "Draft note requires a provider with strict structured output",
                status_code=422,
            )
        if profile.model_allowlist and model not in profile.model_allowlist:
            raise ExecutionAIError(
                "model_not_allowed",
                f"model {model!r} is outside the provider allowlist",
                status_code=422,
            )
        if not profile.is_local:
            if not profile.privacy.permits_sensitive_data:
                raise ExecutionAIError(
                    "privacy_denied",
                    "provider profile does not permit engagement data transfer",
                )
            if not cloud_confirmed:
                raise ExecutionAIError(
                    "cloud_confirmation_required",
                    "explicit confirmation is required to send redacted execution data to a cloud provider",
                    status_code=428,
                )
        try:
            provider = self.provider_factory(profile)
            (
                await validate_engagement_provider_privacy(
                    self.store, engagement, provider
                )
            )
        except ProviderPrivacyViolation as exc:
            record_caught_exception(
                "executions",
                "executions.execution_ai.caught_failure_004",
                "A handled executions operation raised an exception.",
                exc,
                stage="execution_ai",
            )
            raise ExecutionAIError("privacy_denied", str(exc)) from exc
        except (ProviderError, ValueError) as exc:
            record_caught_exception(
                "executions",
                "executions.execution_ai.caught_failure_005",
                "A handled executions operation raised an exception.",
                exc,
                stage="execution_ai",
            )
            raise ExecutionAIError(
                "provider_unavailable", str(exc), status_code=422
            ) from exc
        return execution, profile, provider

    async def _validate_provider_backend(
        self, *, engagement_id: str, provider_id: str, model: str, cloud_confirmed: bool
    ) -> tuple[ProviderProfile, ModelProvider]:
        engagement = await self.store.get(Engagement, engagement_id)
        profile = await self.store.get(ProviderProfile, provider_id)
        if not routable(profile):
            raise ExecutionAIError(
                "provider_unavailable", "provider profile is disabled"
            )
        if profile.model_allowlist and model not in profile.model_allowlist:
            raise ExecutionAIError(
                "model_not_allowed",
                f"model {model!r} is outside the provider allowlist",
                status_code=422,
            )
        if not profile.is_local:
            if not profile.privacy.permits_sensitive_data:
                raise ExecutionAIError(
                    "privacy_denied",
                    "provider profile does not permit engagement data transfer",
                )
            if not cloud_confirmed:
                raise ExecutionAIError(
                    "cloud_confirmation_required",
                    "explicit confirmation is required to send redacted mission data to a cloud provider",
                    status_code=428,
                )
        try:
            provider = self.provider_factory(profile)
            (
                await validate_engagement_provider_privacy(
                    self.store, engagement, provider
                )
            )
        except ProviderPrivacyViolation as exc:
            raise ExecutionAIError("privacy_denied", str(exc)) from exc
        except (ProviderError, ValueError) as exc:
            raise ExecutionAIError(
                "provider_unavailable", str(exc), status_code=422
            ) from exc
        return profile, provider

    async def _mission_context(self, run: AgentRun) -> tuple[str, str, dict[str, Any]]:
        attempts = [
            attempt
            for attempt in (
                await self.store.find_entities(
                    AgentAttempt, {"run_id": run.id}, engagement_id=run.engagement_id
                )
            )
            if attempt.output is not None
        ]
        payload = {
            "kind": "mission_result",
            "mission_id": run.id,
            "objective": redacted_display(run.objective),
            "status": run.status.value,
            "final_summary": redacted_display(
                str(run.metadata.get("final_summary") or "")
            ),
            "attempts": [
                {
                    "task_id": item.task_id,
                    "status": item.status.value,
                    "output": item.output,
                    "error": redacted_display(item.error or ""),
                }
                for item in attempts
            ],
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        redacted = redacted_display(raw)
        context = (
            redacted
            if len(redacted.encode("utf-8")) <= OUTPUT_LIMIT
            else json.dumps(
                {
                    "kind": "mission_result",
                    "mission_id": run.id,
                    "bounded_output_excerpt": bounded_excerpt(
                        redacted, OUTPUT_LIMIT - 1_024, "mission output"
                    ),
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )
        fingerprint = hashlib.sha256(context.encode("utf-8")).hexdigest()
        evidence_ids: set[str] = set()

        def collect_evidence(value: Any) -> None:
            if isinstance(value, dict):
                for key, nested in value.items():
                    if key == "evidence_ids" and isinstance(nested, list):
                        evidence_ids.update(
                            item for item in nested if isinstance(item, str)
                        )
                    else:
                        collect_evidence(nested)
            elif isinstance(value, list):
                for nested in value:
                    collect_evidence(nested)

        collect_evidence(payload)
        return (
            context,
            fingerprint,
            {
                "source_kind": "mission",
                "mission_id": run.id,
                "mission_status": run.status.value,
                "allowed_evidence_ids": sorted(evidence_ids),
            },
        )

    async def _context(
        self, execution: OperatorExecution
    ) -> tuple[str, str, dict[str, Any]]:
        source_artifact = await self.store.get(Artifact, execution.source_artifact_id)
        if not self.artifact_store.verify(source_artifact):
            raise ExecutionAIError(
                "artifact_integrity", "execution source failed integrity verification"
            )
        source = redacted_display(
            self.artifact_store.read(source_artifact).decode("utf-8", errors="replace")
        )
        source_excerpt = bounded_excerpt(source, SOURCE_LIMIT, "source")
        output_parts: list[str] = []
        stream_parts: dict[str, list[str]] = {"stdout": [], "stderr": []}
        # Only this execution's output events, in the order it wrote them, on
        # the (operation_id, sequence) index: never the Project's whole log.
        after_sequence = 0
        while True:
            events = await self.store.replay_operation_events(
                execution.id,
                after_sequence=after_sequence,
                limit=_OUTPUT_EVENT_PAGE,
                event_types=("execution.stdout", "execution.stderr"),
            )
            for event in events:
                text = event.payload.get("text")
                if isinstance(text, str) and text:
                    stream = (
                        "stderr" if event.event_type.endswith("stderr") else "stdout"
                    )
                    clean = redacted_display(text)
                    stream_parts[stream].append(clean)
                    output_parts.append(f"[{stream}] {clean}")
            if len(events) < _OUTPUT_EVENT_PAGE:
                break
            after_sequence = events[-1].sequence
        if not output_parts:
            for stream, artifact_id in (
                ("stdout", execution.redacted_stdout_artifact_id),
                ("stderr", execution.redacted_stderr_artifact_id),
            ):
                if not artifact_id:
                    continue
                artifact = await self.store.get(Artifact, artifact_id)
                if not self.artifact_store.verify(artifact):
                    raise ExecutionAIError(
                        "artifact_integrity",
                        f"redacted {stream} failed integrity verification",
                    )
                text = self.artifact_store.read(artifact).decode(
                    "utf-8", errors="replace"
                )
                if text:
                    clean = redacted_display(text)
                    stream_parts[stream].append(clean)
                    output_parts.append(f"[{stream}] {clean}")
        output_excerpt = bounded_excerpt(
            "".join(output_parts), OUTPUT_LIMIT, "interleaved output"
        )
        evidence_ids = [execution.evidence_id] if execution.evidence_id else []
        payload = {
            "protocol": "nebula.execution-ai-context/v1",
            "engagement_id": execution.engagement_id,
            "execution_id": execution.id,
            "evidence_ids": evidence_ids,
            "language": execution.language,
            "outcome": execution.status.value,
            "exit_code": execution.exit_code,
            "error_code": execution.error_code,
            "execution_output_truncated": execution.output_truncated,
            "source_excerpt": source_excerpt,
            "output_excerpt": output_excerpt,
            "stdout_excerpt": bounded_excerpt(
                "".join(stream_parts["stdout"]), OUTPUT_LIMIT // 2, "stdout"
            ),
            "stderr_excerpt": bounded_excerpt(
                "".join(stream_parts["stderr"]), OUTPUT_LIMIT // 2, "stderr"
            ),
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        fingerprint = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        metadata = {
            "source_fingerprint": execution.source_sha256,
            "execution_evidence_ids": evidence_ids,
            "categories": [
                "engagement and execution identifiers",
                "runtime language and outcome",
                "bounded redacted source excerpt",
                "bounded redacted interleaved output excerpt",
                "linked execution evidence identifiers",
            ],
            "source_limit_bytes": SOURCE_LIMIT,
            "output_limit_bytes": OUTPUT_LIMIT,
        }
        return encoded, fingerprint, metadata

    async def _validate_evidence(
        self, draft: GeneratedDraft, content: GeneratedDraftContent
    ) -> None:
        if draft.metadata.get("source_kind") == "mission":
            allowed = set(draft.metadata.get("allowed_evidence_ids", []))
        else:
            execution = await self.store.get(OperatorExecution, draft.execution_id)
            allowed = {execution.evidence_id} if execution.evidence_id else set()
        if not set(content.evidence_ids) <= allowed:
            raise ExecutionAIError(
                "structured_response_invalid",
                "draft referenced evidence outside its execution context",
                status_code=502,
            )

    async def _deduplicated(
        self,
        execution: OperatorExecution,
        provider_id: str,
        model: str,
        context_fingerprint: str,
        *,
        automatic: bool,
        suggest_next_steps: bool,
        take_notes: bool,
    ) -> GeneratedDraft | None:
        for draft in await self._all_drafts(execution.engagement_id):
            if (
                draft.execution_id == execution.id
                and draft.provider_profile_id == provider_id
                and draft.model == model
                and draft.prompt_version == PROMPT_VERSION
                and draft.context_fingerprint == context_fingerprint
                and bool(draft.metadata.get("automatic")) == automatic
                and bool(draft.metadata.get("suggest_next_steps")) == suggest_next_steps
                and bool(draft.metadata.get("take_notes", True)) == take_notes
            ):
                return draft
        return None

    async def _event(
        self, draft: GeneratedDraft, event_type: str, payload: dict[str, Any]
    ) -> None:
        (
            await self.store.append_operation_event(
                draft.id,
                "generated_draft",
                draft.engagement_id,
                event_type,
                payload,
                actor_id=(await call_async(self.operator_id)),
            )
        )

    async def _all_drafts(
        self, engagement_id: str | None = None
    ) -> list[GeneratedDraft]:
        result: list[GeneratedDraft] = []
        offset = 0
        while True:
            page = await self.store.list_entities(
                GeneratedDraft,
                engagement_id=engagement_id,
                offset=offset,
                limit=1000,
            )
            result.extend(page)
            if len(page) < 1000:
                return result
            offset += len(page)


def bounded_excerpt(value: str, limit: int, label: str) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= limit:
        return value
    marker = f"\n...[{label} middle omitted; total_bytes={len(encoded)}]...\n".encode()
    available = max(0, limit - len(marker))
    head_size = available // 2
    tail_size = available - head_size
    head = encoded[:head_size].decode("utf-8", errors="ignore")
    tail = encoded[len(encoded) - tail_size :].decode("utf-8", errors="ignore")
    result = head + marker.decode() + tail
    while len(result.encode("utf-8")) > limit:
        tail = tail[1:]
        result = head + marker.decode() + tail
    return result


def _observation_body(content: GeneratedDraftContent) -> str:
    sections = [content.summary]
    if content.observations:
        sections.append(
            "Observations:\n" + "\n".join(f"- {item}" for item in content.observations)
        )
    if content.potential_findings:
        sections.append(
            "Potential findings (unverified hypotheses):\n"
            + "\n".join(
                f"- {item.title}: {item.rationale}"
                for item in content.potential_findings
            )
        )
    return "\n\n".join(section for section in sections if section)


__all__ = [
    "DraftEditRequest",
    "DraftNoteRequest",
    "DraftTransitionRequest",
    "ExecutionAIError",
    "ExecutionAIService",
    "ExecutionChatAttachRequest",
    "ExecutionChatAttachment",
    "OUTPUT_LIMIT",
    "PROMPT_VERSION",
    "SOURCE_LIMIT",
    "bounded_excerpt",
]
