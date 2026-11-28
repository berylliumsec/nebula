"""Execution capabilities required by durable project context, beyond SQL shape."""

from sqlalchemy import or_, select
from sqlalchemy.orm import aliased

from .database import (
    EntityRow,
    ProviderToolManifestRow,
    RuntimeCommandRow,
    RuntimeProcessRow,
    RuntimeReleaseRow,
    RuntimeWorkBatchProjectRow,
)
from .deployment_protocol import ReleaseManifest
from .chat_snapshot_parts import TOOLS_OWNERSHIP_KEY
from .runtime_coordination import CoordinationConflict, STORAGE_REPORT_COMMAND

PROVIDER_TOOLS_FEATURE = "provider.tools-context/v1"
PROVIDER_TOOLS_OWNERSHIP_FEATURE = "provider.tools-context-ownership/v1"
STANDING_INSTRUCTIONS_FEATURE = "harness.standing-instructions/v1"
HOST_SEARCH_FEATURE = "host.web-search-query/v1"
WORK_BATCH_FEATURE = "project.work-batch/v1"
STORAGE_REPORT_FEATURE = STORAGE_REPORT_COMMAND


async def required_context_features(session, project_id: str) -> set[str]:
    return await runtime_context_features(
        session, project_id
    ) | await entity_context_features(session, project_id)


async def runtime_context_features(session, project_id: str) -> set[str]:
    """Requirements read from small, indexed runtime tables.

    These rows do not advance the project's checkpoint generation, so a
    caller that grants ownership reads them under its ownership fence.
    """
    required = set()
    if (
        await session.scalar(
            select(RuntimeCommandRow.id)
            .where(
                RuntimeCommandRow.project_id == project_id,
                RuntimeCommandRow.name == STORAGE_REPORT_COMMAND,
                RuntimeCommandRow.state.in_(("queued", "running", "uncertain")),
            )
            .limit(1)
        )
        is not None
    ):
        # A storage report waiting to run needs an owner that can run it;
        # admission, recovery and handoff all check this before a grant.
        required.add(STORAGE_REPORT_FEATURE)
    if (
        await session.scalar(
            select(RuntimeWorkBatchProjectRow.batch_id)
            .where(
                RuntimeWorkBatchProjectRow.project_id == project_id,
                RuntimeWorkBatchProjectRow.state.in_(("waiting", "barrier")),
            )
            .limit(1)
        )
        is not None
    ):
        required.add(WORK_BATCH_FEATURE)
    return required


async def entity_context_features(session, project_id: str) -> set[str]:
    """Requirements read from project entities and provider tool manifests.

    On a large project these JSON scans take seconds, longer than a lease
    renewal can wait. Never run them while holding a live owner's ownership
    row FOR UPDATE: its renewal updates that row and would expire behind the
    scan. Every table read here advances the project's checkpoint
    generation, so a caller that needs an exact answer reads it outside the
    fence and asserts that generation under the fence.
    """
    required = set()
    if (
        await session.scalar(
            select(ProviderToolManifestRow.session_id)
            .where(ProviderToolManifestRow.project_id == project_id)
            .limit(1)
        )
        is not None
    ):
        # Historical revisions also own fork/recovery knowledge, including an
        # empty current revision after source revocation.
        required.add(PROVIDER_TOOLS_FEATURE)
    turn = EntityRow
    part = aliased(EntityRow)
    snapshot = turn.payload["request_snapshot"]
    referenced_proof = (
        select(part.id)
        .where(
            part.id == snapshot["snapshot_parts"]["model_request"].as_string(),
            part.kind == "chat_snapshot_parts",
            part.engagement_id == project_id,
            part.engagement_id == turn.engagement_id,
            part.payload["session_id"].as_string()
            == turn.payload["session_id"].as_string(),
            part.payload["value"]["core_tools_section"]["version"].as_integer() == 1,
        )
        .exists()
    )
    if (
        await session.scalar(
            select(turn.id)
            .where(
                turn.kind == "chat_turns",
                turn.engagement_id == project_id,
                or_(
                    snapshot[TOOLS_OWNERSHIP_KEY].as_integer() == 1,
                    snapshot["model_request"]["core_tools_section"][
                        "version"
                    ].as_integer()
                    == 1,
                    referenced_proof,
                ),
            )
            .limit(1)
        )
        is not None
    ):
        # The inline projection covers new writers; exact inline/referenced
        # request proofs also fence previously stored unprojected snapshots.
        required.add(PROVIDER_TOOLS_OWNERSHIP_FEATURE)
    if (
        await session.scalar(
            select(EntityRow.id)
            .where(
                EntityRow.engagement_id == project_id,
                EntityRow.kind.in_(("harness_sessions", "harness_turns")),
                EntityRow.payload["metadata"]["standing_instructions"]["sha256"]
                .as_string()
                .is_not(None),
            )
            .limit(1)
        )
        is not None
    ):
        required.add(STANDING_INSTRUCTIONS_FEATURE)
    project = aliased(EntityRow)
    if (
        await session.scalar(
            select(EntityRow.id)
            .join(
                project, project.payload["scope_policy_id"].as_string() == EntityRow.id
            )
            .where(
                project.id == project_id,
                project.kind == "engagements",
                EntityRow.kind == "scope_policies",
                EntityRow.engagement_id == project_id,
                EntityRow.payload["web_search"].as_boolean().is_(True),
                EntityRow.payload["local_only"].as_boolean().is_not(True),
            )
            .limit(1)
        )
        is not None
    ):
        required.add(HOST_SEARCH_FEATURE)
    return required


async def require_runtime_context(
    session,
    project_id: str,
    runtime_id: str,
    *,
    entity_features: set[str] | None = None,
) -> None:
    """Refuse ``runtime_id`` when it cannot preserve this project's context.

    ``entity_features`` is ``entity_context_features`` read before the
    caller's ownership fence; only the runtime tables are read here then.
    """
    required = (
        await required_context_features(session, project_id)
        if entity_features is None
        else await runtime_context_features(session, project_id) | entity_features
    )
    if not required:
        return
    process = await session.get(RuntimeProcessRow, runtime_id)
    release = await session.get(RuntimeReleaseRow, process.version) if process else None
    available = (
        set(ReleaseManifest.model_validate(release.manifest).features)
        if release
        else set()
    )
    missing = required - available
    if missing:
        raise CoordinationConflict(
            "Retain this project's execution version: the target cannot preserve "
            + ", ".join(sorted(missing))
        )
