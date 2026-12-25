"""API-only entity ownership, reference, and provider-profile validation."""

from __future__ import annotations

from .diagnostics import record_caught_exception

import re
from dataclasses import dataclass
from typing import Any, NoReturn

from .domain import (
    ReportTemplate,
    ENTITY_MODELS,
    Advisory,
    AgentAttempt,
    AgentRun,
    Approval,
    Artifact,
    Asset,
    BrowserAction,
    BrowserHandoff,
    BrowserIdentity,
    BrowserSession,
    BrowserTrafficExchange,
    BrowserWebSocketFrame,
    ChatMessage,
    ChatAgentMessage,
    ChatSession,
    ChatTurn,
    Correlation,
    Engagement,
    Entity,
    Evidence,
    Finding,
    GeneratedDraft,
    HarnessProfile,
    HarnessInteraction,
    HarnessSession,
    HarnessTurn,
    Identity,
    KnowledgeSource,
    McpServerProfile,
    Observation,
    OperatorExecution,
    OperatorProfile,
    ProviderProfile,
    PROVIDED_HARNESS_KINDS,
    Remediation,
    Report,
    ReportRender,
    ReportStatus,
    ScopePolicy,
    Service,
    SoftwareComponent,
    SourceSnapshot,
    Task,
    ToolCall,
    entity_engagement_id,
)
from . import report_workspace
from .providers import provider_from_profile
from .relations import ResourceRelationService
from .storage import ConflictError, NebulaStore, NotFoundError


class ApiEntityValidationError(ValueError):
    """A REST mutation would persist an orphan or invalid ownership edge."""


@dataclass(frozen=True)
class ReferenceRule:
    field: str
    target: type[Entity]
    many: bool = False
    same_engagement: bool = True


_REFERENCE_RULES: dict[type[Entity], tuple[ReferenceRule, ...]] = {
    Engagement: (
        ReferenceRule("scope_policy_id", ScopePolicy),
        ReferenceRule("owner_id", OperatorProfile, same_engagement=False),
    ),
    Service: (ReferenceRule("asset_id", Asset),),
    Identity: (ReferenceRule("asset_ids", Asset, many=True),),
    BrowserSession: (ReferenceRule("identity_id", BrowserIdentity),),
    BrowserTrafficExchange: (
        ReferenceRule("session_id", BrowserSession),
        ReferenceRule("identity_id", BrowserIdentity),
        ReferenceRule("scope_policy_id", ScopePolicy),
        ReferenceRule("request_body_artifact_id", Artifact),
        ReferenceRule("response_body_artifact_id", Artifact),
        ReferenceRule("replay_of_exchange_id", BrowserTrafficExchange),
    ),
    BrowserWebSocketFrame: (
        ReferenceRule("session_id", BrowserSession),
        ReferenceRule("exchange_id", BrowserTrafficExchange),
        ReferenceRule("payload_artifact_id", Artifact),
    ),
    BrowserAction: (
        ReferenceRule("session_id", BrowserSession),
        ReferenceRule("identity_id", BrowserIdentity),
        ReferenceRule("scope_policy_id", ScopePolicy),
        ReferenceRule("evidence_ids", Evidence, many=True),
    ),
    BrowserHandoff: (ReferenceRule("session_id", BrowserSession),),
    SoftwareComponent: (
        ReferenceRule("asset_id", Asset),
        ReferenceRule("service_id", Service),
        ReferenceRule("source_evidence_ids", Evidence, many=True),
    ),
    Observation: (
        ReferenceRule("asset_ids", Asset, many=True),
        ReferenceRule("service_ids", Service, many=True),
        ReferenceRule("evidence_ids", Evidence, many=True),
    ),
    Evidence: (
        ReferenceRule("artifact_id", Artifact),
        ReferenceRule("finding_id", Finding),
        ReferenceRule("asset_ids", Asset, many=True),
        ReferenceRule("tool_call_id", ToolCall),
        ReferenceRule("execution_id", OperatorExecution),
        ReferenceRule("captured_by", OperatorProfile, same_engagement=False),
    ),
    Artifact: (ReferenceRule("parent_artifact_id", Artifact),),
    Remediation: (ReferenceRule("finding_id", Finding),),
    Finding: (
        ReferenceRule("asset_ids", Asset, many=True),
        ReferenceRule("service_ids", Service, many=True),
        ReferenceRule("evidence_ids", Evidence, many=True),
        ReferenceRule("observation_ids", Observation, many=True),
        ReferenceRule("correlation_ids", Correlation, many=True),
        ReferenceRule("remediation_id", Remediation),
        ReferenceRule("verifier_id", OperatorProfile, same_engagement=False),
    ),
    Advisory: (
        ReferenceRule("source_snapshot_id", SourceSnapshot, same_engagement=False),
    ),
    SourceSnapshot: (ReferenceRule("artifact_id", Artifact, same_engagement=False),),
    Correlation: (
        ReferenceRule("component_id", SoftwareComponent),
        ReferenceRule("service_id", Service),
        ReferenceRule("supporting_evidence_ids", Evidence, many=True),
        ReferenceRule("conflicting_evidence_ids", Evidence, many=True),
        ReferenceRule("analyst_id", OperatorProfile, same_engagement=False),
    ),
    AgentRun: (
        ReferenceRule("supervisor_provider_id", ProviderProfile, same_engagement=False),
        ReferenceRule("harness_profile_id", HarnessProfile, same_engagement=False),
        ReferenceRule("harness_session_id", HarnessSession),
    ),
    ChatSession: (
        ReferenceRule("provider_profile_id", ProviderProfile, same_engagement=False),
        ReferenceRule("harness_profile_id", HarnessProfile, same_engagement=False),
        ReferenceRule("harness_session_id", HarnessSession),
    ),
    HarnessSession: (
        ReferenceRule("harness_profile_id", HarnessProfile, same_engagement=False),
        ReferenceRule(
            "mcp_server_ids", McpServerProfile, many=True, same_engagement=False
        ),
    ),
    HarnessTurn: (
        ReferenceRule("harness_session_id", HarnessSession),
        ReferenceRule("chat_session_id", ChatSession),
        ReferenceRule("chat_turn_id", ChatTurn),
        ReferenceRule("run_id", AgentRun),
    ),
    HarnessInteraction: (
        ReferenceRule("harness_turn_id", HarnessTurn),
        ReferenceRule("harness_session_id", HarnessSession),
        ReferenceRule("chat_session_id", ChatSession),
        ReferenceRule("run_id", AgentRun),
    ),
    ChatMessage: (
        ReferenceRule("session_id", ChatSession),
        ReferenceRule("provider_profile_id", ProviderProfile, same_engagement=False),
    ),
    ChatAgentMessage: (
        ReferenceRule("sender_session_id", ChatSession),
        ReferenceRule("recipient_session_id", ChatSession),
        ReferenceRule("transcript_message_id", ChatMessage),
    ),
    OperatorExecution: (
        ReferenceRule("operator_id", OperatorProfile, same_engagement=False),
        ReferenceRule("source_artifact_id", Artifact),
        ReferenceRule("stdout_artifact_id", Artifact),
        ReferenceRule("stderr_artifact_id", Artifact),
        ReferenceRule("redacted_stdout_artifact_id", Artifact),
        ReferenceRule("redacted_stderr_artifact_id", Artifact),
        ReferenceRule("manifest_artifact_id", Artifact),
        ReferenceRule("evidence_id", Evidence),
    ),
    GeneratedDraft: (
        ReferenceRule("execution_id", OperatorExecution),
        ReferenceRule("provider_profile_id", ProviderProfile, same_engagement=False),
        ReferenceRule("observation_id", Observation),
    ),
    Task: (
        ReferenceRule("run_id", AgentRun),
        ReferenceRule("parent_task_id", Task),
        ReferenceRule("depends_on", Task, many=True),
    ),
    AgentAttempt: (
        ReferenceRule("run_id", AgentRun),
        ReferenceRule("task_id", Task),
        ReferenceRule("provider_profile_id", ProviderProfile, same_engagement=False),
    ),
    ToolCall: (
        ReferenceRule("run_id", AgentRun),
        ReferenceRule("task_id", Task),
        ReferenceRule("approval_id", Approval),
        ReferenceRule("mcp_server_id", McpServerProfile, same_engagement=False),
        ReferenceRule("result_artifact_id", Artifact),
    ),
    Approval: (
        ReferenceRule("run_id", AgentRun),
        ReferenceRule("task_id", Task),
        ReferenceRule("tool_call_id", ToolCall),
    ),
    KnowledgeSource: (ReferenceRule("artifact_id", Artifact),),
    Report: (
        ReferenceRule("finding_ids", Finding, many=True),
        ReferenceRule("observation_ids", Observation, many=True),
        ReferenceRule("artifact_ids", Artifact, many=True),
    ),
    ReportRender: (
        ReferenceRule("report_id", Report),
        ReferenceRule("snapshot_artifact_id", Artifact),
        ReferenceRule("pdf_artifact_id", Artifact),
    ),
}


class ApiEntityValidator:
    """Validate only generic REST writes; direct store/import paths stay unchanged."""

    def __init__(self, store: NebulaStore) -> None:
        self.store = store

    async def validate_create(self, entity: Entity) -> None:
        if (
            isinstance(entity, HarnessProfile)
            and entity.kind not in PROVIDED_HARNESS_KINDS
        ):
            raise ApiEntityValidationError(
                f"harness kind {entity.kind.value!r} is not provided"
            )
        if isinstance(entity, Report):
            self._strict_limits(entity)
            (await self._validate_report_goals(entity, entity.goal_session_ids))
            if entity.template_id is not None:
                # Later edits rely on the snapshot alone, so a template can
                # be removed without stranding the reports made from it.
                (
                    await self._referenced_entity(
                        entity,
                        field="template_id",
                        target_model=ReportTemplate,
                        target_id=entity.template_id,
                        expected_engagement=entity.engagement_id,
                    )
                )
        (await self._validate(entity))

    async def validate_update(self, current: Entity, candidate: Entity) -> None:
        if type(current) is not type(candidate):
            raise ApiEntityValidationError("entity type cannot be changed")
        if isinstance(current, Report) and isinstance(candidate, Report):
            if (
                current.template_id != candidate.template_id
                or current.template_snapshot != candidate.template_snapshot
            ):
                raise ApiEntityValidationError(
                    "a report keeps the template it was created with"
                )
            if current.proposed_edits != candidate.proposed_edits:
                raise ApiEntityValidationError(
                    "accept or reject proposed edits through their own route"
                )
            self._strict_limits(candidate)
            # A goal chat deleted after it was linked must not block later
            # edits, so only newly linked goals are checked.
            added = [
                session_id
                for session_id in candidate.goal_session_ids
                if session_id not in current.goal_session_ids
            ]
            (await self._validate_report_goals(candidate, added))
        if (
            isinstance(current, Engagement)
            and isinstance(candidate, Engagement)
            and current.workspace_path != candidate.workspace_path
        ):
            raise ApiEntityValidationError(
                "A project folder cannot be changed through a generic project edit"
            )
        if (
            isinstance(current, HarnessProfile)
            and isinstance(candidate, HarnessProfile)
            and current.kind != candidate.kind
        ):
            raise ApiEntityValidationError("harness kind cannot be changed")
        if (
            isinstance(current, HarnessProfile)
            and isinstance(candidate, HarnessProfile)
            and current.home_directory != candidate.home_directory
        ):
            offset = 0
            while True:
                sessions = await self.store.list_entities(
                    HarnessSession, offset=offset, limit=1000
                )
                if any(
                    session.harness_profile_id == current.id for session in sessions
                ):
                    raise ApiEntityValidationError(
                        "This account folder is attached to existing sessions. "
                        "Add a separate harness profile and select it in Assistant to switch accounts."
                    )
                if len(sessions) < 1000:
                    break
                offset += len(sessions)
        current_owner = entity_engagement_id(current)
        candidate_owner = entity_engagement_id(candidate)
        if current_owner != candidate_owner:
            raise ApiEntityValidationError(
                f"{current.entity_kind} engagement ownership cannot be changed"
            )
        (await self._validate(candidate))

    async def validate_delete(self, target: Entity) -> None:
        """Reject deletion when any durable entity still references the target."""

        if isinstance(target, Report) and target.status == ReportStatus.FINAL:
            raise ConflictError("a signed final report cannot be deleted")
        # Only entities with a reference rule for this target can block its
        # deletion. Scanning and validating every stored artifact made a small
        # harness catalog deletion take longer than an interactive request.
        candidate_models = (
            ENTITY_MODELS
            if isinstance(target, Engagement)
            else tuple(
                model
                for model in ENTITY_MODELS
                if any(
                    rule.target is type(target)
                    for rule in _REFERENCE_RULES.get(model, ())
                )
                or (isinstance(target, Advisory) and model is Correlation)
            )
        )
        # Rows that no longer validate are skipped (and recorded) rather than
        # failing the delete: one corrupt record of any kind used to turn every
        # generic DELETE into an internal error.
        for model in candidate_models:
            references = [
                (rule.field, target.id, rule.many)
                for rule in _REFERENCE_RULES.get(model, ())
                if rule.target is type(target)
            ]
            if isinstance(target, Advisory) and model is Correlation:
                references.append(("advisory_id", target.advisory_id, False))
            candidates = (
                self.store.iter_readable_entities(model)
                if isinstance(target, Engagement)
                else self.store.iter_reference_candidates(model, references)
            )
            async for candidate in candidates:
                if type(candidate) is type(target) and candidate.id == target.id:
                    continue
                if (
                    isinstance(target, Engagement)
                    and entity_engagement_id(candidate) == target.id
                ):
                    self._delete_conflict(target, candidate, "engagement_id")
                if (
                    isinstance(target, Advisory)
                    and isinstance(candidate, Correlation)
                    and candidate.advisory_id == target.advisory_id
                ):
                    self._delete_conflict(target, candidate, "advisory_id")
                for rule in _REFERENCE_RULES.get(type(candidate), ()):
                    if rule.target is not type(target):
                        continue
                    raw = getattr(candidate, rule.field)
                    values = raw if rule.many else [raw]
                    if target.id in values:
                        self._delete_conflict(target, candidate, rule.field)
        # A link made through the relations API is not in any stored array.
        field = await ResourceRelationService(self.store).referencing_field(target)
        if field is not None:
            self._raise_delete_conflict(target, field)

    @staticmethod
    def _strict_limits(report: Report) -> None:
        try:
            report_workspace.check_strict_limits(report)
        except ValueError as exc:
            raise ApiEntityValidationError(str(exc)) from exc

    async def _validate_report_goals(
        self, report: Report, session_ids: list[str]
    ) -> None:
        for session_id in session_ids:
            (
                await self._referenced_entity(
                    report,
                    field="goal_session_ids",
                    target_model=ChatSession,
                    target_id=session_id,
                    expected_engagement=report.engagement_id,
                )
            )

    async def _validate(self, entity: Entity) -> None:
        owner_id = entity_engagement_id(entity)
        if owner_id is not None and not isinstance(entity, Engagement):
            (
                await self._referenced_entity(
                    entity,
                    field="engagement_id",
                    target_model=Engagement,
                    target_id=owner_id,
                    expected_engagement=owner_id,
                )
            )
        for rule in _REFERENCE_RULES.get(type(entity), ()):
            raw = getattr(entity, rule.field)
            values = raw if rule.many else [raw]
            for target_id in dict.fromkeys(value for value in values if value):
                (
                    await self._referenced_entity(
                        entity,
                        field=rule.field,
                        target_model=rule.target,
                        target_id=target_id,
                        expected_engagement=owner_id if rule.same_engagement else None,
                    )
                )
        if isinstance(entity, Report):
            for transform in entity.note_transforms:
                (
                    await self._referenced_entity(
                        entity,
                        field="note_transforms.observation_id",
                        target_model=Observation,
                        target_id=transform.observation_id,
                        expected_engagement=owner_id,
                    )
                )
        if isinstance(entity, ProviderProfile):
            self._validate_provider(entity)
        if isinstance(entity, Report) and (
            entity.status == ReportStatus.FINAL
            or entity.signed_off_by is not None
            or entity.signed_off_at is not None
        ):
            raise ApiEntityValidationError(
                "report finalization requires a dedicated signed workflow"
            )

    async def _referenced_entity(
        self,
        entity: Entity,
        *,
        field: str,
        target_model: type[Entity],
        target_id: str,
        expected_engagement: str | None,
    ) -> Entity:
        try:
            target = await self.store.get(target_model, target_id)
        except NotFoundError as exc:
            record_caught_exception(
                "api",
                "api.api_validation.caught_failure_001",
                "A handled api operation raised an exception.",
                exc,
                stage="api_validation",
            )
            raise ApiEntityValidationError(
                f"{entity.entity_kind}.{field} references missing "
                f"{target_model.entity_kind} entity: {target_id}"
            ) from exc
        if expected_engagement is not None:
            actual_engagement = entity_engagement_id(target)
            if actual_engagement != expected_engagement:
                raise ApiEntityValidationError(
                    f"{entity.entity_kind}.{field} references "
                    f"{target_model.entity_kind} owned by engagement "
                    f"{actual_engagement!r}; expected {expected_engagement!r}"
                )
        return target

    @staticmethod
    def _raise_delete_conflict(target: Entity, field: str) -> NoReturn:
        raise ConflictError(
            f"{target.entity_kind} entity {target.id!r} is still referenced by "
            f"{field}; remove the reference first"
        )

    @classmethod
    def _delete_conflict(cls, target: Entity, candidate: Entity, field: str) -> None:
        cls._raise_delete_conflict(target, f"{candidate.entity_kind}.{field}")

    @staticmethod
    def _validate_provider(profile: ProviderProfile) -> None:
        if not profile.name.strip():
            raise ApiEntityValidationError("provider name cannot be blank")
        if profile.provider_type != profile.provider_type.strip():
            raise ApiEntityValidationError(
                "provider_type cannot contain surrounding whitespace"
            )
        if profile.endpoint is not None and not profile.endpoint.strip():
            raise ApiEntityValidationError("provider endpoint cannot be blank")
        if profile.secret_ref and not re.fullmatch(
            r"(?:env:[A-Za-z_][A-Za-z0-9_]*|(?:vault|session):[0-9a-f]{32})",
            profile.secret_ref,
        ):
            raise ApiEntityValidationError(
                "provider secret_ref must use env:NAME, vault:ID, or session:ID"
            )
        if any(
            model != model.strip() or not model for model in profile.model_allowlist
        ):
            raise ApiEntityValidationError(
                "provider model_allowlist entries must be non-blank and trimmed"
            )
        if len(profile.model_allowlist) != len(set(profile.model_allowlist)):
            raise ApiEntityValidationError(
                "provider model_allowlist entries must be unique"
            )
        default_model: Any = profile.metadata.get("default_model")
        if default_model is not None:
            if not isinstance(default_model, str) or not default_model.strip():
                raise ApiEntityValidationError(
                    "provider metadata.default_model must be a non-blank string"
                )
            if profile.model_allowlist and default_model not in profile.model_allowlist:
                raise ApiEntityValidationError(
                    "provider default_model is outside model_allowlist"
                )
        if profile.provider_type == "vertex":
            options = profile.metadata.get("options")
            if not isinstance(options, dict) or any(
                not isinstance(options.get(field), str) or not options[field].strip()
                for field in ("project", "location")
            ):
                raise ApiEntityValidationError(
                    "Vertex provider profiles require project and location options"
                )
        try:
            runtime = provider_from_profile(profile)
        except ValueError as exc:
            record_caught_exception(
                "api",
                "api.api_validation.caught_failure_002",
                "A handled api operation raised an exception.",
                exc,
                stage="api_validation",
            )
            raise ApiEntityValidationError(str(exc)) from exc
        if profile.is_local != runtime.config.local:
            raise ApiEntityValidationError(
                "provider is_local must match the provider catalog locality"
            )


__all__ = ["ApiEntityValidationError", "ApiEntityValidator"]
