"""Resolve public references to SQL project ownership, never to a default owner."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, unquote

from sqlalchemy import or_, select

from .database import (
    DeploymentHostRow,
    EntityRow,
    MemoryJobRow,
    ProjectAdmissionHoldRow,
    ProjectOwnershipRow,
    RuntimeCommandRow,
    RuntimeInstanceRow,
    RuntimeProcessRow,
    RuntimeReleaseRow,
    RuntimeResourceRow,
)
from .deployment_protocol import GLOBAL_EXECUTION_PROJECT, ReleaseManifest
from .runtime_coordination import (
    CoordinationConflict,
    RuntimeCoordination,
    project_worker_commands,
)
from .runtime_delivery import HttpIntent
from .runtime_own_work import ProjectOwnWork
from .runtime_http import HttpUpstream
from .runtime_ipc import (
    ProjectRuntimeUnavailable,
    RuntimeCredentials,
    RuntimeIpcError,
    UnownedProjectRequest,
)
from .runtime_routes import forwarding_lane
from .runtime_view_leases import live_view_lease


# Storage rows that name their source but no project.
_SOURCE_OWNED_STORAGE_KINDS = frozenset(
    {"storage_dispatches", "storage_incidents", "storage_actions"}
)


# The largest list of IDs a route accepts (2,000 scope import candidates), with
# room for the other references of that request.
MAX_REFERENCES = 2_000 + 256
_QUERY_REFERENCES = 500

# Fields holding a tool's arguments, its published data or an operator's
# free-form answer. Their keys belong to that tool, so a "project_id" there is not a Nebula project.
# The item or project named in the path decides the owner of these requests.
_OPAQUE_FIELDS = (
    (re.compile(r"/api/v1/approvals/[^/]+/decision"), "edited_arguments"),
    (re.compile(r"/api/v1/harness-interactions/[^/]+/decision"), "response"),
    (re.compile(r"/api/v1/projects/[^/]+/structured-results"), "result"),
    (re.compile(r"/api/v1/projects/[^/]+/structured-results"), "hints"),
)


_PROJECT_EDIT = re.compile(r"/api/v1/engagements/[^/]+")


def _refuse_parent_change(intent: HttpIntent, payload) -> None:
    """Send a hierarchy change to the one route that can check it.

    A project's worker sees only its own project, so it can neither find the
    new parent nor rule out a cycle. The Work batch route checks the whole
    hierarchy and coordinates with every affected project's worker.
    """
    changes = payload.get("changes") if isinstance(payload, dict) else None
    if (
        intent.method == "PATCH"
        and _PROJECT_EDIT.fullmatch(intent.path)
        and isinstance(changes, dict)
        and changes.get("parent_engagement_id") is not None
    ):
        raise CoordinationConflict(
            "A project edit cannot change its parent. Send PATCH "
            "/api/v1/work/projects with project_ids and parent_engagement_id"
        )


def _without_opaque_fields(path: str, payload):
    if isinstance(payload, dict):
        opaque = {field for route, field in _OPAQUE_FIELDS if route.fullmatch(path)}
        return {key: value for key, value in payload.items() if key not in opaque}
    return payload


def _references(path: str, query: bytes, payload) -> tuple[set[str], set[str]]:
    segments = [unquote(part) for part in path.split("/") if part]
    if len(segments) > 64:
        raise CoordinationConflict("Request path contains too many references")
    references = {part for part in segments if len(part) <= 200}
    explicit = {
        segments[index + 1]
        for index, part in enumerate(segments[:-1])
        if part == "engagements"
    }

    def add(name, value):
        if isinstance(value, str) and value and len(value) <= 200:
            if name in {"engagement_id", "project_id"}:
                explicit.add(value)
            if name.endswith(("_id", "_ids")) or name in {"id", "ids"}:
                references.add(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    add(name, item)

    try:
        for key, value in parse_qsl(query.decode("ascii"), max_num_fields=128):
            add(key, value)
    except (ValueError, UnicodeError):
        raise CoordinationConflict(
            "Request query contains too many or invalid references"
        ) from None
    pending, visited = [(_without_opaque_fields(path, payload), 0)], 0
    while pending:
        value, depth = pending.pop()
        visited += 1
        if visited > 4096 or depth > 24 or len(references) > MAX_REFERENCES:
            raise CoordinationConflict("Request contains too many nested references")
        if isinstance(value, dict):
            for key, child in value.items():
                add(key, child)
                if isinstance(child, (dict, list)):
                    pending.append((child, depth + 1))
        elif isinstance(value, list):
            pending.extend(
                (child, depth + 1) for child in value if isinstance(child, (dict, list))
            )
    return references | explicit, explicit


class RuntimeRouting:
    def __init__(
        self,
        coordination: RuntimeCoordination,
        credential_directory: Path,
        *,
        request_admission: bool = False,
    ):
        self.coordination = coordination
        self.credentials = RuntimeCredentials(credential_directory)
        self.request_admission = request_admission
        self.own_work = ProjectOwnWork()

    async def _demand(self, project_id: str):
        if self.request_admission and project_id != GLOBAL_EXECUTION_PROJECT:
            # Keep a stable fencing counter for project references, but leave
            # worker demand to auto-admission: open chats, chat starts and
            # queued project commands. Reads never admit a worker.
            async with self.coordination._write() as session:
                await self.coordination._ensure_project(session, project_id)

    async def _project(self, path: str, query: bytes, payload=None) -> str:
        references, explicit = _references(path, query, payload)
        ordered = sorted(references)
        chunks = [
            ordered[start : start + _QUERY_REFERENCES]
            for start in range(0, len(ordered), _QUERY_REFERENCES)
        ]
        async with self.coordination.database.session() as session:
            rows = [
                row
                for chunk in chunks
                for row in await session.scalars(
                    select(EntityRow).where(EntityRow.id.in_(chunk))
                )
            ]
            projects: set[str] = set()
            sources: set[str] = set()
            for row in rows:
                if row.kind == "engagements":
                    projects.add(row.id)
                elif row.engagement_id is not None:
                    projects.add(row.engagement_id)
                elif row.kind in _SOURCE_OWNED_STORAGE_KINDS:
                    source = (row.payload or {}).get("source_id")
                    if isinstance(source, str) and source:
                        sources.add(source)
            if sources:
                # Storage dispatches, incidents and actions carry no project.
                # They belong to their source's project; a missing source
                # leaves them to the host-work owner, which refuses them.
                projects.update(
                    project
                    for project in await session.scalars(
                        select(EntityRow.engagement_id).where(
                            EntityRow.id.in_(sources),
                            EntityRow.kind == "storage_sources",
                        )
                    )
                    if project is not None
                )
            known_projects = {row.id for row in rows if row.kind == "engagements"}
            if explicit - known_projects:
                raise CoordinationConflict("The referenced project does not exist")
            for chunk in chunks:
                projects.update(
                    await session.scalars(
                        select(RuntimeResourceRow.project_id).where(
                            RuntimeResourceRow.id.in_(chunk),
                            RuntimeResourceRow.state != "closed",
                        )
                    )
                )
                projects.update(
                    await session.scalars(
                        select(MemoryJobRow.project_id).where(
                            MemoryJobRow.id.in_(chunk),
                            MemoryJobRow.project_id.is_not(None),
                        )
                    )
                )
        if len(projects) > 1:
            raise CoordinationConflict(
                "This request references multiple projects; choose one project"
            )
        return next(iter(projects), GLOBAL_EXECUTION_PROJECT)

    async def project_for(self, intent: HttpIntent) -> str:
        payload = None
        content_type = next(
            (value for name, value in intent.headers if name == "content-type"), ""
        )
        if (
            content_type.split(";", 1)[0].strip() == "application/json"
            and intent.body_base64
        ):
            try:
                payload = json.loads(intent.body())
            except (ValueError, UnicodeError, RecursionError):
                raise CoordinationConflict(
                    "Invalid JSON cannot be routed to an execution owner"
                ) from None
        _refuse_parent_change(intent, payload)
        project = await self._project(
            intent.path, intent.query.encode("ascii"), payload
        )
        await self._demand(project)
        return project

    async def supports_chat_acceptance(self, project_id: str) -> bool:
        return await self.supports_feature(project_id, "chat.accept/v1")

    async def supports_chat_resume(self, project_id: str) -> bool:
        return await self.supports_feature(project_id, "chat.resume/v1")

    async def supports_feature(self, project_id: str, feature: str) -> bool:
        async with self.coordination.database.session() as session:
            owner = await session.get(ProjectOwnershipRow, project_id)
            process = (
                await session.get(RuntimeProcessRow, owner.runtime_id)
                if owner is not None and owner.runtime_id
                else None
            )
            if process is None:
                return False
            release = await session.get(RuntimeReleaseRow, process.version)
            return (
                release is not None
                and feature in ReleaseManifest.model_validate(release.manifest).features
            )

    async def _target(
        self,
        session,
        runtime_id: str | None,
        role: str,
        lane: Literal["read", "work", "control"],
    ) -> HttpUpstream:
        process = (
            await session.get(RuntimeProcessRow, runtime_id) if runtime_id else None
        )
        instance = (
            await session.get(RuntimeInstanceRow, runtime_id) if runtime_id else None
        )
        now = await self.coordination._clock_ms(session)
        if (
            process is None
            or instance is None
            or process.role != role
            or instance.role != role
            or process.state != "ready"
            or instance.lease_expires_at_ms <= now
        ):
            detail = (
                "The authoritative runtime is unavailable; saved work remains queued"
            )
            if role == "execution":
                # The project's owner is assigned but its process is not ready.
                raise ProjectRuntimeUnavailable(detail, reason="starting")
            raise RuntimeIpcError(detail)
        return HttpUpstream(
            process.endpoint,
            self.credentials.read(process.credential_reference),
            lane=lane,
        )

    async def upstream_for(self, scope: dict) -> HttpUpstream:
        project = await self._project(scope["path"], scope.get("query_string", b""))
        lane = forwarding_lane(scope)
        # HTTP reads observe existing ownership. Claims and command admission
        # establish the fencing counter without making these reads take a writer.
        if lane != "read" or scope.get("type") == "websocket":
            await self._demand(project)
        async with self.coordination.database.session() as session:
            owner = await session.get(ProjectOwnershipRow, project)
            if owner is not None and owner.retirement_requested:
                raise ProjectRuntimeUnavailable(
                    "The project worker is closing; retry after a chat is opened",
                    reason="closing",
                )
            now = await self.coordination._clock_ms(session)
            if owner is None and project == GLOBAL_EXECUTION_PROJECT:
                # Nothing the request references belongs to a project (an
                # unknown or deleted ID), and host work has no worker to start.
                raise UnownedProjectRequest("Nothing in this Core matches this request")
            if owner is None or owner.runtime_id is None:
                reason, detail = await self._admission_reason(session, project)
                raise ProjectRuntimeUnavailable(
                    detail or "The project has no live execution owner", reason=reason
                )
            if owner.lease_expires_at_ms <= now:
                # Automatic recovery readmits an owner whose lease expired.
                raise ProjectRuntimeUnavailable(
                    "The project has no live execution owner", reason="starting"
                )
            return await self._target(session, owner.runtime_id, "execution", lane)

    async def _admission_reason(
        self, session, project_id: str
    ) -> tuple[str, str | None]:
        """ "starting" when Core admits a worker by itself, otherwise "idle".

        Mirrors the admission demand: queued project commands, pending chat
        starts, the project's own unfinished work and, for an active project,
        an unarchived chat or an open project view (a live view lease). Reads
        never admit a worker, so an idle project waits for the operator to
        resume work in it. Wanted work whose start a host gate refuses is
        "held", with the gate's reason.
        """
        if project_id == GLOBAL_EXECUTION_PROJECT:
            return "starting", None
        if await self._demand_reason(session, project_id) == "idle":
            return "idle", None
        hold = await session.get(ProjectAdmissionHoldRow, project_id)
        return ("held", hold.reason) if hold is not None else ("starting", None)

    async def _demand_reason(self, session, project_id: str) -> str:
        pending_chat_start = (
            select(RuntimeCommandRow.id)
            .where(
                RuntimeCommandRow.project_id == project_id,
                RuntimeCommandRow.chat_start.is_(True),
                RuntimeCommandRow.state.in_(("queued", "running", "uncertain")),
            )
            .exists()
        )
        if await session.scalar(
            select(or_(project_worker_commands(project_id), pending_chat_start))
        ):
            return "starting"
        now = await self.coordination._clock_ms(session)
        if (await self.own_work.projects(session, now, project_id)).starts:
            return "starting"
        status = await session.scalar(
            select(EntityRow.payload["status"].as_string()).where(
                EntityRow.id == project_id, EntityRow.kind == "engagements"
            )
        )
        if status == "archived":
            return "idle"
        open_chat = (
            select(EntityRow.id)
            .where(
                EntityRow.kind == "chat_sessions",
                EntityRow.engagement_id == project_id,
                EntityRow.payload["metadata"]["archived_at"].as_string().is_(None),
            )
            .exists()
        )
        if await session.scalar(select(open_chat)):
            return "starting"
        viewed = live_view_lease(project_id, now)
        return "starting" if await session.scalar(select(viewed)) else "idle"

    async def api_upstream(self, scope: dict) -> HttpUpstream:
        async with self.coordination.database.session() as session:
            host = await session.get(DeploymentHostRow, "host")
            return await self._target(
                session,
                host.api_runtime_id if host else None,
                "api",
                forwarding_lane(scope),
            )
