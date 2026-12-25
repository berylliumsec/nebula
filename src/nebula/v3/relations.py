"""Authoritative typed resource relations and reciprocal lineage queries."""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import case, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .database import EntityRow, ResourceRelationRow
from .stored_entities import decode_stored, restore_unknown, stored_unknown
from .domain import (
    ENTITY_MODEL_BY_KIND,
    Entity,
    Evidence,
    Finding,
    Observation,
    RelationPredicate,
    Report,
    ReportStatus,
    ResourceKind,
    ResourceRef,
    ResourceResolution,
    ResourceRelation,
    ResourceRelationCreate,
    ResourceRelationSet,
    entity_engagement_id,
    utc_now,
)
from .storage import (
    ConflictError,
    NebulaStore,
    NotFoundError,
    _entity_lookup_fields,
    revision_conflict,
)


RESOURCE_ENTITY_KINDS: dict[ResourceKind, str] = {
    ResourceKind.PROJECT: "engagements",
    ResourceKind.CONVERSATION: "chat_sessions",
    ResourceKind.NOTE: "observations",
    ResourceKind.SOURCE: "knowledge",
    ResourceKind.LIBRARY_ITEM: "library_items",
    ResourceKind.ASSET: "assets",
    ResourceKind.EVIDENCE: "evidence",
    ResourceKind.FINDING: "findings",
    ResourceKind.REPORT: "reports",
    ResourceKind.TERMINAL_COMMAND: "command_executions",
    ResourceKind.BROWSER_SESSION: "browser_sessions",
    ResourceKind.BROWSER_EXCHANGE: "browser_traffic",
    ResourceKind.MISSION: "runs",
    ResourceKind.TERMINAL_SESSION: "automation_sessions",
    ResourceKind.RECEIPT: "action_intents",
    ResourceKind.EXECUTION: "operator_executions",
    ResourceKind.APPROVAL: "approvals",
    ResourceKind.ARTIFACT: "artifacts",
}

# Every endpoint kind must name a durable entity; a stale name here made every
# browser exchange resolve as deleted, so the map is checked when it is built.
_UNMAPPED_ENDPOINT_KINDS = sorted(
    kind for kind in RESOURCE_ENTITY_KINDS.values() if kind not in ENTITY_MODEL_BY_KIND
)
if _UNMAPPED_ENDPOINT_KINDS:
    raise RuntimeError(
        "RESOURCE_ENTITY_KINDS names entity kinds without a model: "
        + ", ".join(_UNMAPPED_ENDPOINT_KINDS)
    )


async def resolve_resource_ref(
    store: NebulaStore, ref: ResourceRef
) -> ResourceResolution:
    """Resolve canonical identity from SQL without invoking an execution owner."""
    model = ENTITY_MODEL_BY_KIND.get(RESOURCE_ENTITY_KINDS.get(ref.kind) or "")
    if model is None:
        return ResourceResolution(ref=ref, label=ref.id, state="inaccessible")
    try:
        entity = await store.get(model, ref.id)
    except NotFoundError:
        # diagnostic-expected: absence is a successful deleted-resource result.
        return ResourceResolution(ref=ref, label=ref.id, state="deleted")
    project_id = entity_engagement_id(entity)
    label = getattr(entity, "name", None) or getattr(entity, "title", None) or ref.id
    if ref.project_id is not None and project_id != ref.project_id:
        return ResourceResolution(
            ref=ref, label=label, state="wrong_project", actual_project_id=project_id
        )
    return ResourceResolution(
        ref=ref.model_copy(
            update={"project_id": project_id, "revision": entity.revision}
        ),
        label=(
            getattr(entity, "name", None)
            or getattr(entity, "title", None)
            or getattr(entity, "filename", None)
            or ref.id
        ),
        state="available",
        actual_project_id=project_id,
    )


VALID_ENDPOINTS: dict[RelationPredicate, set[tuple[ResourceKind, ResourceKind]]] = {
    RelationPredicate.AFFECTS: {(ResourceKind.FINDING, ResourceKind.ASSET)},
    RelationPredicate.SUPPORTS: {(ResourceKind.EVIDENCE, ResourceKind.FINDING)},
    RelationPredicate.INCLUDES: {
        (ResourceKind.REPORT, ResourceKind.FINDING),
        (ResourceKind.REPORT, ResourceKind.NOTE),
    },
    RelationPredicate.REFERENCES: {
        (ResourceKind.NOTE, ResourceKind.EVIDENCE),
        (ResourceKind.NOTE, ResourceKind.SOURCE),
        (ResourceKind.CONVERSATION, ResourceKind.EVIDENCE),
        (ResourceKind.CONVERSATION, ResourceKind.SOURCE),
    },
    RelationPredicate.PRODUCED_BY: {
        (ResourceKind.EVIDENCE, ResourceKind.EXECUTION),
        (ResourceKind.EVIDENCE, ResourceKind.TERMINAL_COMMAND),
        (ResourceKind.EVIDENCE, ResourceKind.BROWSER_EXCHANGE),
    },
    RelationPredicate.DERIVED_FROM: {
        (ResourceKind.EVIDENCE, ResourceKind.EVIDENCE),
        (ResourceKind.EVIDENCE, ResourceKind.ARTIFACT),
    },
}

INVERSE_LABELS: dict[RelationPredicate, str] = {
    RelationPredicate.AFFECTS: "affected by",
    RelationPredicate.SUPPORTS: "supported by",
    RelationPredicate.INCLUDES: "included in",
    RelationPredicate.REFERENCES: "referenced by",
    RelationPredicate.PRODUCED_BY: "produced",
    RelationPredicate.DERIVED_FROM: "source of",
}

# The entity field each controlled edge is projected into, and which end of the
# edge holds that field. The entity at the other end is the one it references.
PROJECTED_FIELDS: tuple[
    tuple[ResourceKind, RelationPredicate, ResourceKind, bool, str], ...
] = (
    (
        ResourceKind.FINDING,
        RelationPredicate.AFFECTS,
        ResourceKind.ASSET,
        True,
        "asset_ids",
    ),
    (
        ResourceKind.EVIDENCE,
        RelationPredicate.SUPPORTS,
        ResourceKind.FINDING,
        True,
        "finding_id",
    ),
    (
        ResourceKind.EVIDENCE,
        RelationPredicate.SUPPORTS,
        ResourceKind.FINDING,
        False,
        "evidence_ids",
    ),
    (
        ResourceKind.NOTE,
        RelationPredicate.REFERENCES,
        ResourceKind.EVIDENCE,
        True,
        "evidence_ids",
    ),
    (
        ResourceKind.REPORT,
        RelationPredicate.INCLUDES,
        ResourceKind.FINDING,
        True,
        "finding_ids",
    ),
    (
        ResourceKind.REPORT,
        RelationPredicate.INCLUDES,
        ResourceKind.NOTE,
        True,
        "observation_ids",
    ),
)

LEGACY_RELATION_MODELS = (Observation, Evidence, Finding, Report)
LEGACY_EDGE_PAGE = 500

LegacyEdge = tuple[ResourceKind, str, RelationPredicate, ResourceKind, str]
EdgeKey = tuple[str, str, str, str, str]


def _edge_key(row: ResourceRelationRow) -> EdgeKey:
    return (
        row.source_kind,
        row.source_id,
        row.predicate,
        row.target_kind,
        row.target_id,
    )


def _relation(row: ResourceRelationRow) -> ResourceRelation:
    return ResourceRelation(
        id=row.id,
        project_id=row.project_id,
        source=ResourceRef(
            project_id=row.project_id,
            kind=ResourceKind(row.source_kind),
            id=row.source_id,
            revision=row.source_revision,
        ),
        predicate=RelationPredicate(row.predicate),
        target=ResourceRef(
            project_id=row.project_id,
            kind=ResourceKind(row.target_kind),
            id=row.target_id,
            revision=row.target_revision,
        ),
        attribution=row.attribution,
        provenance=row.provenance,
        revision=row.revision,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class ResourceRelationService:
    def __init__(self, store: NebulaStore) -> None:
        self.store = store

    @staticmethod
    def _validate_shape(
        predicate: RelationPredicate, source: ResourceRef, target: ResourceRef
    ) -> None:
        if (source.kind, target.kind) not in VALID_ENDPOINTS[predicate]:
            raise ValueError(
                f"{predicate.value} does not accept {source.kind.value} -> {target.kind.value}"
            )

    @staticmethod
    async def _validate_endpoint(
        session: AsyncSession, ref: ResourceRef, project_id: str
    ) -> EntityRow:
        expected_kind = RESOURCE_ENTITY_KINDS.get(ref.kind)
        if expected_kind is None:
            raise ValueError(f"{ref.kind.value} is not a durable relation endpoint")
        row = await session.get(EntityRow, ref.id)
        if row is None or row.kind != expected_kind:
            raise NotFoundError(
                f"relation endpoint not found: {ref.kind.value}/{ref.id}"
            )
        if row.engagement_id != project_id:
            raise ValueError(f"relation endpoint {ref.id} belongs to another project")
        if ref.project_id != project_id:
            raise ValueError(f"relation reference {ref.id} has the wrong project")
        if ref.revision is not None and row.revision != ref.revision:
            raise revision_conflict(row.kind, ref.id, ref.revision, row.revision)
        return row

    async def create(
        self, project_id: str, request: ResourceRelationCreate
    ) -> ResourceRelation:
        self._validate_shape(request.predicate, request.source, request.target)
        async with self.store.database.session() as session:
            source = await self._validate_endpoint(session, request.source, project_id)
            target = await self._validate_endpoint(session, request.target, project_id)
            now = utc_now()
            row = ResourceRelationRow(
                id=str(uuid4()),
                project_id=project_id,
                source_kind=request.source.kind.value,
                source_id=request.source.id,
                source_revision=source.revision,
                predicate=request.predicate.value,
                target_kind=request.target.kind.value,
                target_id=request.target.id,
                target_revision=target.revision,
                attribution=request.attribution,
                provenance=request.provenance,
                revision=1,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            try:
                (await session.flush())
            except IntegrityError as exc:
                # diagnostic-expected: the unique edge constraint is the durable
                # duplicate-prevention authority exposed as a revision conflict.
                raise ConflictError("resource relation already exists") from exc
            return _relation(row)

    async def list_relations(
        self,
        project_id: str,
        *,
        resource: ResourceRef | None = None,
        predicate: RelationPredicate | None = None,
        limit: int = 200,
    ) -> list[ResourceRelation]:
        statement = select(ResourceRelationRow).where(
            ResourceRelationRow.project_id == project_id
        )
        if resource is not None:
            if resource.project_id != project_id:
                raise ValueError("relation query reference has the wrong project")
            statement = statement.where(
                or_(
                    (ResourceRelationRow.source_kind == resource.kind.value)
                    & (ResourceRelationRow.source_id == resource.id),
                    (ResourceRelationRow.target_kind == resource.kind.value)
                    & (ResourceRelationRow.target_id == resource.id),
                )
            )
        if predicate is not None:
            statement = statement.where(
                ResourceRelationRow.predicate == predicate.value
            )
        statement = statement.order_by(
            ResourceRelationRow.created_at, ResourceRelationRow.id
        ).limit(min(max(limit, 1), 500))
        async with self.store.database.session() as session:
            return [_relation(row) for row in (await session.scalars(statement))]

    async def delete(
        self, project_id: str, relation_id: str, expected_revision: int
    ) -> None:
        async with self.store.database.session() as session:
            row = await session.get(ResourceRelationRow, relation_id)
            if row is None or row.project_id != project_id:
                raise NotFoundError(f"resource relation not found: {relation_id}")
            if row.revision != expected_revision:
                raise revision_conflict(
                    ResourceRelationRow.__tablename__,
                    relation_id,
                    expected_revision,
                    row.revision,
                )
            if (
                row.predicate == RelationPredicate.INCLUDES.value
                and row.source_kind == ResourceKind.REPORT.value
            ):
                report = await session.get(EntityRow, row.source_id)
                if (
                    report is not None
                    and report.payload.get("status") == ReportStatus.FINAL.value
                ):
                    raise ConflictError("final report relations are retained")
            (await session.delete(row))
            await self._drop_stored_reference(session, row)

    @staticmethod
    async def _drop_stored_reference(
        session: AsyncSession, edge: ResourceRelationRow
    ) -> None:
        """Take a removed edge out of the entity fields that stored a copy of it.

        Reads project those fields from the edges, but the delete guard scans
        the stored ones. The entity's revision stays: what a client reads of it
        changed with the edge, not with this copy.
        """

        # Reading the row again must see an edge dropped just before this one.
        await session.flush()
        for source, predicate, target, source_holds, field in PROJECTED_FIELDS:
            if (edge.source_kind, edge.predicate, edge.target_kind) != (
                source.value,
                predicate.value,
                target.value,
            ):
                continue
            held_id, other_id = (
                (edge.source_id, edge.target_id)
                if source_holds
                else (edge.target_id, edge.source_id)
            )
            row = await session.get(
                EntityRow, held_id, with_for_update=True, populate_existing=True
            )
            if row is None:
                continue
            stored = row.payload.get(field)
            payload = dict(row.payload)
            if isinstance(stored, list) and other_id in stored:
                payload[field] = [item for item in stored if item != other_id]
            elif stored == other_id:
                payload[field] = None
            else:
                continue
            if field == "observation_ids":
                # A note's rewritten section is only valid while it is included.
                payload["note_transforms"] = [
                    item
                    for item in payload.get("note_transforms") or []
                    if item.get("observation_id") != other_id
                ]
            try:
                decode_stored(ENTITY_MODEL_BY_KIND[row.kind], payload)
            except ValueError:
                # diagnostic-expected: a confirmed finding must name evidence;
                # without it the record could not be read again, so its copy
                # stays until the finding itself is edited.
                continue
            row.payload = payload

    async def reports_including(self, note: Observation) -> list[str]:
        """The reports an edge makes include ``note``, stored in them or not."""

        # Plain ``EntityRow``: see ``referencing_field``.
        async with self.store.database.session() as session:
            return list(
                await session.scalars(
                    select(EntityRow.id)
                    .join(
                        ResourceRelationRow,
                        ResourceRelationRow.source_id == EntityRow.id,
                    )
                    .where(
                        ResourceRelationRow.project_id == note.engagement_id,
                        ResourceRelationRow.source_kind == ResourceKind.REPORT.value,
                        ResourceRelationRow.predicate
                        == RelationPredicate.INCLUDES.value,
                        ResourceRelationRow.target_kind == ResourceKind.NOTE.value,
                        ResourceRelationRow.target_id == note.id,
                    )
                )
            )

    async def reconcile(self, request: ResourceRelationSet) -> list[ResourceRelation]:
        desired = {(target.kind.value, target.id): target for target in request.targets}
        if len(desired) != len(request.targets):
            raise ValueError("relation targets must be unique")
        async with self.store.database.session() as session:
            source = await self._validate_endpoint(
                session, request.source, request.project_id
            )
            if (
                request.expected_source_revision is not None
                and source.revision != request.expected_source_revision
            ):
                raise revision_conflict(
                    source.kind,
                    source.id,
                    request.expected_source_revision,
                    source.revision,
                )
            for target in request.targets:
                self._validate_shape(request.predicate, request.source, target)
                await self._validate_endpoint(session, target, request.project_id)
            existing = list(
                (
                    await session.scalars(
                        select(ResourceRelationRow).where(
                            ResourceRelationRow.project_id == request.project_id,
                            ResourceRelationRow.source_kind
                            == request.source.kind.value,
                            ResourceRelationRow.source_id == request.source.id,
                            ResourceRelationRow.predicate == request.predicate.value,
                        )
                    )
                )
            )
            for row in existing:
                if (row.target_kind, row.target_id) not in desired:
                    if (
                        request.source.kind == ResourceKind.REPORT
                        and source.payload.get("status") == ReportStatus.FINAL.value
                    ):
                        raise ConflictError("final report relations are retained")
                    (await session.delete(row))
                    await self._drop_stored_reference(session, row)
            present = {(row.target_kind, row.target_id) for row in existing}
            now = utc_now()
            for target in request.targets:
                if (target.kind.value, target.id) in present:
                    continue
                target_row = await session.get(EntityRow, target.id)
                session.add(
                    ResourceRelationRow(
                        id=str(uuid4()),
                        project_id=request.project_id,
                        source_kind=request.source.kind.value,
                        source_id=request.source.id,
                        source_revision=source.revision,
                        predicate=request.predicate.value,
                        target_kind=target.kind.value,
                        target_id=target.id,
                        target_revision=target_row.revision if target_row else None,
                        attribution=request.attribution,
                        provenance=request.provenance,
                        revision=1,
                        created_at=now,
                        updated_at=now,
                    )
                )
            (await session.flush())
            return [
                _relation(row)
                for row in (
                    await session.scalars(
                        select(ResourceRelationRow)
                        .where(
                            ResourceRelationRow.project_id == request.project_id,
                            ResourceRelationRow.source_kind
                            == request.source.kind.value,
                            ResourceRelationRow.source_id == request.source.id,
                            ResourceRelationRow.predicate == request.predicate.value,
                        )
                        .order_by(
                            ResourceRelationRow.created_at, ResourceRelationRow.id
                        )
                    )
                )
            ]

    async def referencing_field(self, target: Entity) -> str | None:
        """Name one existing entity's field that an edge fills with ``target``.

        Such an edge is a reference like any stored one, but it can exist only
        in the relations table, where a scan of entity payloads misses it.

        The query names ``EntityRow`` itself, not an alias or a subquery: in an
        execution worker, ``ExecutionSQLScope`` refuses project tables found
        only in a subquery, and its criteria do not fit an aliased join.
        """

        async with self.store.database.session() as session:
            for source, predicate, end, source_holds, field in PROJECTED_FIELDS:
                referenced = end if source_holds else source
                if RESOURCE_ENTITY_KINDS[referenced] != target.entity_kind:
                    continue
                held_id, target_id = (
                    (ResourceRelationRow.source_id, ResourceRelationRow.target_id)
                    if source_holds
                    else (ResourceRelationRow.target_id, ResourceRelationRow.source_id)
                )
                found = await session.scalar(
                    select(EntityRow.id)
                    .join(ResourceRelationRow, held_id == EntityRow.id)
                    .where(
                        ResourceRelationRow.project_id == entity_engagement_id(target),
                        ResourceRelationRow.source_kind == source.value,
                        ResourceRelationRow.predicate == predicate.value,
                        ResourceRelationRow.target_kind == end.value,
                        target_id == target.id,
                    )
                    .limit(1)
                )
                if found is not None:
                    kind = RESOURCE_ENTITY_KINDS[source if source_holds else end]
                    return f"{kind}.{field}"
        return None

    @staticmethod
    def _controlled_relation_filter(
        entity: Entity, entity_ids: list[str] | None = None
    ):
        """Match exactly the edges the entity's compatibility arrays project.

        Edges outside this set (for example a note referencing a knowledge
        source) are owned by the relations API alone and must survive edits
        of the legacy arrays.
        """

        project_id = getattr(entity, "engagement_id")
        ids = [entity.id] if entity_ids is None else entity_ids
        if isinstance(entity, Finding):
            return or_(
                (ResourceRelationRow.project_id == project_id)
                & (ResourceRelationRow.source_kind == ResourceKind.FINDING.value)
                & (ResourceRelationRow.source_id.in_(ids))
                & (ResourceRelationRow.predicate == RelationPredicate.AFFECTS.value)
                & (ResourceRelationRow.target_kind == ResourceKind.ASSET.value),
                (ResourceRelationRow.project_id == project_id)
                & (ResourceRelationRow.target_kind == ResourceKind.FINDING.value)
                & (ResourceRelationRow.target_id.in_(ids))
                & (ResourceRelationRow.predicate == RelationPredicate.SUPPORTS.value)
                & (ResourceRelationRow.source_kind == ResourceKind.EVIDENCE.value),
            )
        if isinstance(entity, Observation):
            kind, predicate, target_kinds = (
                ResourceKind.NOTE,
                RelationPredicate.REFERENCES,
                [ResourceKind.EVIDENCE.value],
            )
        elif isinstance(entity, Evidence):
            kind, predicate, target_kinds = (
                ResourceKind.EVIDENCE,
                RelationPredicate.SUPPORTS,
                [ResourceKind.FINDING.value],
            )
        else:
            kind, predicate, target_kinds = (
                ResourceKind.REPORT,
                RelationPredicate.INCLUDES,
                [ResourceKind.FINDING.value, ResourceKind.NOTE.value],
            )
        return (
            (ResourceRelationRow.project_id == project_id)
            & (ResourceRelationRow.source_kind == kind.value)
            & (ResourceRelationRow.source_id.in_(ids))
            & (ResourceRelationRow.predicate == predicate.value)
            & (ResourceRelationRow.target_kind.in_(target_kinds))
        )

    @staticmethod
    def _unique_ids(field: str, values: list[str]) -> list[str]:
        repeated = sorted({value for value in values if values.count(value) > 1})
        if repeated:
            raise ValueError(f"{field} must not repeat ids: {', '.join(repeated)}")
        return values

    @classmethod
    def _desired_legacy_edges(cls, entity: Entity) -> list[LegacyEdge]:
        if isinstance(entity, Finding):
            return [
                (
                    ResourceKind.FINDING,
                    entity.id,
                    RelationPredicate.AFFECTS,
                    ResourceKind.ASSET,
                    item,
                )
                for item in cls._unique_ids("asset_ids", entity.asset_ids)
            ] + [
                (
                    ResourceKind.EVIDENCE,
                    item,
                    RelationPredicate.SUPPORTS,
                    ResourceKind.FINDING,
                    entity.id,
                )
                for item in cls._unique_ids("evidence_ids", entity.evidence_ids)
            ]
        if isinstance(entity, Evidence):
            return (
                [
                    (
                        ResourceKind.EVIDENCE,
                        entity.id,
                        RelationPredicate.SUPPORTS,
                        ResourceKind.FINDING,
                        entity.finding_id,
                    )
                ]
                if entity.finding_id
                else []
            )
        if isinstance(entity, Observation):
            return [
                (
                    ResourceKind.NOTE,
                    entity.id,
                    RelationPredicate.REFERENCES,
                    ResourceKind.EVIDENCE,
                    item,
                )
                for item in cls._unique_ids("evidence_ids", entity.evidence_ids)
            ]
        if isinstance(entity, Report):
            return [
                (
                    ResourceKind.REPORT,
                    entity.id,
                    RelationPredicate.INCLUDES,
                    ResourceKind.FINDING,
                    item,
                )
                for item in cls._unique_ids("finding_ids", entity.finding_ids)
            ] + [
                (
                    ResourceKind.REPORT,
                    entity.id,
                    RelationPredicate.INCLUDES,
                    ResourceKind.NOTE,
                    item,
                )
                for item in cls._unique_ids("observation_ids", entity.observation_ids)
            ]
        return []

    async def _controlled_edge_rows(
        self, session: AsyncSession, entity: Entity
    ) -> list[ResourceRelationRow]:
        """Page through every controlled edge; the public list cap must not apply."""

        statement = (
            select(ResourceRelationRow)
            .where(self._controlled_relation_filter(entity))
            .order_by(ResourceRelationRow.created_at, ResourceRelationRow.id)
        )
        rows: list[ResourceRelationRow] = []
        offset = 0
        while True:
            page = list(
                (
                    await session.scalars(
                        statement.offset(offset).limit(LEGACY_EDGE_PAGE)
                    )
                )
            )
            rows.extend(page)
            if len(page) < LEGACY_EDGE_PAGE:
                return rows
            offset += len(page)

    @staticmethod
    def _legacy_projection(
        entity: Entity, rows: list[ResourceRelationRow]
    ) -> dict[str, object]:
        def targets(predicate: RelationPredicate, kind: ResourceKind) -> list[str]:
            return [
                row.target_id
                for row in rows
                if row.source_id == entity.id
                and row.predicate == predicate.value
                and row.target_kind == kind.value
            ]

        if isinstance(entity, Finding):
            return {
                "asset_ids": targets(RelationPredicate.AFFECTS, ResourceKind.ASSET),
                "evidence_ids": [
                    row.source_id
                    for row in rows
                    if row.target_id == entity.id
                    and row.predicate == RelationPredicate.SUPPORTS.value
                    and row.source_kind == ResourceKind.EVIDENCE.value
                ],
            }
        if isinstance(entity, Evidence):
            return {
                "finding_id": next(
                    iter(targets(RelationPredicate.SUPPORTS, ResourceKind.FINDING)),
                    None,
                )
            }
        if isinstance(entity, Observation):
            return {
                "evidence_ids": targets(
                    RelationPredicate.REFERENCES, ResourceKind.EVIDENCE
                )
            }
        if isinstance(entity, Report):
            return {
                "finding_ids": targets(
                    RelationPredicate.INCLUDES, ResourceKind.FINDING
                ),
                "observation_ids": targets(
                    RelationPredicate.INCLUDES, ResourceKind.NOTE
                ),
            }
        return {}

    async def sync_legacy_edges(self, session: AsyncSession, entity: Entity) -> None:
        """Reconcile the controlled edges to the entity's arrays as a delta.

        Edges already present keep their rows and ids; only edges the arrays no
        longer name are deleted and only edges they newly name are added. Callers
        pass an entity whose untouched arrays reflect the current edges, so an
        edit of one field cannot drop or resurrect edges written through the
        relations API.
        """

        desired = self._desired_legacy_edges(entity)
        existing = {
            _edge_key(row): row
            for row in (await self._controlled_edge_rows(session, entity))
        }
        wanted = {
            (
                source_kind.value,
                source_id,
                predicate.value,
                target_kind.value,
                target_id,
            )
            for source_kind, source_id, predicate, target_kind, target_id in desired
        }
        for key, row in existing.items():
            if key not in wanted:
                (await session.delete(row))
        project_id = getattr(entity, "engagement_id")
        now = utc_now()
        for (
            source_kind,
            source_id,
            predicate,
            target_kind,
            target_id,
        ) in desired:
            key = (
                source_kind.value,
                source_id,
                predicate.value,
                target_kind.value,
                target_id,
            )
            if key in existing:
                continue
            source = await self._validate_endpoint(
                session,
                ResourceRef(project_id=project_id, kind=source_kind, id=source_id),
                project_id,
            )
            target = await self._validate_endpoint(
                session,
                ResourceRef(project_id=project_id, kind=target_kind, id=target_id),
                project_id,
            )
            session.add(
                ResourceRelationRow(
                    id=str(uuid4()),
                    project_id=project_id,
                    source_kind=source_kind.value,
                    source_id=source_id,
                    source_revision=source.revision,
                    predicate=predicate.value,
                    target_kind=target_kind.value,
                    target_id=target_id,
                    target_revision=target.revision,
                    attribution="legacy-api",
                    provenance={"source": "legacy-array-write"},
                    revision=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        (await session.flush())

    async def create_legacy_entity(self, entity: Entity) -> Entity:
        """Atomically create a compatibility entity and its authoritative edges."""

        self._desired_legacy_edges(entity)
        async with self.store.database.session() as session:
            row = EntityRow(
                id=entity.id,
                kind=entity.entity_kind,
                engagement_id=getattr(entity, "engagement_id"),
                revision=entity.revision,
                payload=entity.model_dump(mode="json"),
                **_entity_lookup_fields(entity),
                created_at=entity.created_at,
                updated_at=entity.updated_at,
            )
            session.add(row)
            try:
                (await session.flush())
                (await self.sync_legacy_edges(session, entity))
            except IntegrityError as exc:
                # diagnostic-expected: legacy create is one atomic conflict domain.
                raise ConflictError(f"entity already exists: {entity.id}") from exc
            return entity

    async def replace_legacy_entity(
        self, current: Entity, candidate: Entity, *, expected_revision: int
    ) -> Entity:
        """Atomically replace legacy fields and reconcile their edge projection."""

        self._desired_legacy_edges(candidate)
        async with self.store.database.session() as session:
            row = await session.get(EntityRow, current.id)
            if row is None or row.kind != current.entity_kind:
                raise NotFoundError(
                    f"{current.entity_kind} entity not found: {current.id}"
                )
            if row.revision != expected_revision:
                raise revision_conflict(
                    current.entity_kind, current.id, expected_revision, row.revision
                )
            updated = candidate.model_copy(
                update={
                    "id": current.id,
                    "created_at": current.created_at,
                    "updated_at": utc_now(),
                    "revision": current.revision + 1,
                }
            )
            # Keep keys a newer release stored that this release does not define.
            row.payload = restore_unknown(
                updated.model_dump(mode="json"),
                stored_unknown(decode_stored(type(updated), row.payload)),
            )
            row.revision = updated.revision
            row.updated_at = updated.updated_at
            row.engagement_id = getattr(updated, "engagement_id")
            for field, value in _entity_lookup_fields(updated).items():
                setattr(row, field, value)
            try:
                (await self.sync_legacy_edges(session, updated))
            except IntegrityError as exc:
                # diagnostic-expected: a relations-API write raced this edit; the
                # unique edge constraint reports it as a revision-style conflict.
                raise ConflictError(
                    f"relations of {current.entity_kind} {current.id} changed "
                    "while the update was in progress"
                ) from exc
            return updated

    async def project_legacy(self, entity: Entity) -> Entity:
        """Project compatibility arrays from edges so they cannot be stale authority."""

        return (await self.project_legacy_many([entity]))[0]

    async def project_legacy_many(self, entities: list[Entity]) -> list[Entity]:
        """Enrich a page with bounded queries instead of a AsyncSession per result.

        Group by owner and type so reciprocal finding edges and unrelated
        projects retain exactly the single-record projection rules. Chunk IDs
        below SQLite's parameter limit; stream every matching edge without the
        public relation-list cap. Ordering within each entity stays unchanged.

        An edge whose other end was deleted is left out. Projecting it would
        give the entity a missing reference, which every later edit is refused
        for; the next edit removes the edge. A final report is never edited and
        keeps what it was signed with.
        """

        groups: dict[tuple[str, str], list[Entity]] = {}
        for entity in entities:
            if isinstance(entity, LEGACY_RELATION_MODELS):
                groups.setdefault(
                    (entity.engagement_id, entity.entity_kind), []
                ).append(entity)
        if not groups:
            return entities
        projected: dict[str, Entity] = {}
        async with self.store.database.session() as session:
            for group in groups.values():
                for start in range(0, len(group), 250):
                    batch = group[start : start + 250]
                    rows_by_id: dict[str, list[ResourceRelationRow]] = {
                        entity.id: [] for entity in batch
                    }
                    signed = {
                        entity.id
                        for entity in batch
                        if isinstance(entity, Report)
                        and entity.status == ReportStatus.FINAL
                    }
                    other_end = (
                        case(
                            (
                                ResourceRelationRow.predicate
                                == RelationPredicate.SUPPORTS.value,
                                ResourceRelationRow.source_id,
                            ),
                            else_=ResourceRelationRow.target_id,
                        )
                        if isinstance(batch[0], Finding)
                        else ResourceRelationRow.target_id
                    )
                    # Plain ``EntityRow``: see ``referencing_field``.
                    statement = (
                        select(ResourceRelationRow, EntityRow.id)
                        .outerjoin(EntityRow, EntityRow.id == other_end)
                        .where(
                            self._controlled_relation_filter(batch[0], list(rows_by_id))
                        )
                        .order_by(
                            ResourceRelationRow.created_at, ResourceRelationRow.id
                        )
                    )
                    for row, live_id in (await session.execute(statement)).yield_per(
                        LEGACY_EDGE_PAGE
                    ):
                        identity = (
                            row.target_id
                            if isinstance(batch[0], Finding)
                            and row.predicate == RelationPredicate.SUPPORTS.value
                            else row.source_id
                        )
                        if live_id is not None or identity in signed:
                            rows_by_id[identity].append(row)
                    for entity in batch:
                        projected[entity.id] = entity.model_copy(
                            update=self._legacy_projection(
                                entity, rows_by_id[entity.id]
                            )
                        )
        return [projected.get(entity.id, entity) for entity in entities]
