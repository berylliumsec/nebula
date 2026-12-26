"""Privacy-preserving metadata projection and federated resource search."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import (
    ColumnElement,
    Row,
    and_,
    case,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .action_registry import ActionRegistry
from .diagnostics import create_diagnostic_task
from .database import EntityRow, SearchDocumentRow
from .deployment_protocol import RESERVED_PROJECT_IDS
from .domain import (
    ActionResolutionRequest,
    ResourceKind,
    ResourceRef,
    SearchResponse,
    SearchResult,
    SearchScope,
)
from .storage import NebulaStore, not_temporary_chat_session


@dataclass(frozen=True)
class SearchProjection:
    resource_kind: ResourceKind
    label: str
    description: str = ""
    breadcrumb: str = ""
    content: str = ""


# Rows a stale-projection repair reads or rewrites per transaction.
REPAIR_PAGE = 1000
# How long a search waits for a repair before answering from a partial index.
REPAIR_WAIT_SECONDS = 5.0

INDEXED_ENTITY_KINDS = (
    "engagements",
    "chat_sessions",
    "observations",
    "knowledge",
    "library_items",
    "assets",
    "evidence",
    "findings",
    "reports",
    "command_executions",
    "automation_sessions",
    "browser_sessions",
    "runs",
    "operator_executions",
    "approvals",
    "action_intents",
)


def _text(value: object, limit: int = 2000) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        value = " ".join(str(item) for item in value)
    return str(value).strip()[:limit]


def _safe_url(value: object) -> str:
    """Keep useful location metadata while dropping credentials and query secrets."""

    if not isinstance(value, str):
        return ""
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))[:2000]


def project_search_document(
    kind: str, payload: dict[str, object]
) -> SearchProjection | None:
    """Return only explicitly permitted durable metadata; never arbitrary payload JSON."""

    status = _text(payload.get("status"), 100)
    if kind == "engagements":
        if payload.get("id") in RESERVED_PROJECT_IDS:
            # Core's own projects are not the operator's to find.
            return None
        return SearchProjection(
            ResourceKind.PROJECT,
            _text(payload.get("name"), 500),
            _text(payload.get("description")),
            "Projects",
            " ".join(
                filter(
                    None,
                    [
                        _text(payload.get("tags")),
                        _text(payload.get("workspace_path"), 2000),
                    ],
                )
            ),
        )
    if kind == "chat_sessions":
        metadata = payload.get("metadata")
        if isinstance(metadata, dict) and (
            metadata.get("temporary_assistant") is True
            or metadata.get("side_chat") is True
        ):
            return None
        return SearchProjection(
            ResourceKind.CONVERSATION,
            _text(payload.get("title"), 500) or "Conversation",
            _text(payload.get("model"), 300),
            "Workbench",
        )
    if kind == "observations":
        return SearchProjection(
            ResourceKind.NOTE,
            _text(payload.get("title"), 500) or "Note",
            _text(payload.get("body")),
            "Notes",
            _text(payload.get("observation_type"), 200),
        )
    if kind == "knowledge":
        return SearchProjection(
            ResourceKind.SOURCE,
            _text(payload.get("name") or payload.get("title"), 500) or "Source",
            _text(payload.get("citation") or payload.get("description")),
            "Sources",
            _text(payload.get("source_type"), 200),
        )
    if kind == "library_items":
        return SearchProjection(
            ResourceKind.LIBRARY_ITEM,
            _text(payload.get("name") or payload.get("title"), 500) or "Library item",
            _text(payload.get("citation") or payload.get("description")),
            "Library",
            _text(payload.get("source_type"), 200),
        )
    if kind == "assets":
        return SearchProjection(
            ResourceKind.ASSET,
            _text(payload.get("name"), 500),
            _text(payload.get("hostname") or payload.get("address")),
            "Assets",
            _text(payload.get("tags")),
        )
    if kind == "evidence":
        return SearchProjection(
            ResourceKind.EVIDENCE,
            _text(payload.get("title"), 500),
            _text(payload.get("description")),
            "Evidence",
            " ".join(
                filter(
                    None,
                    [
                        _text(payload.get("evidence_type"), 100),
                        _text(payload.get("sha256"), 100),
                    ],
                )
            ),
        )
    if kind == "findings":
        return SearchProjection(
            ResourceKind.FINDING,
            _text(payload.get("title"), 500),
            _text(payload.get("description")),
            "Findings",
            " ".join(
                filter(
                    None,
                    [
                        status,
                        _text(payload.get("severity"), 100),
                        _text(payload.get("cve_ids")),
                        _text(payload.get("cwe_ids")),
                    ],
                )
            ),
        )
    if kind == "reports":
        return SearchProjection(
            ResourceKind.REPORT,
            _text(payload.get("title"), 500),
            _text(payload.get("executive_summary")),
            "Reports",
            status,
        )
    if kind == "command_executions":
        # The command and its digest are metadata; output and errors are deliberately absent.
        return SearchProjection(
            ResourceKind.TERMINAL_COMMAND,
            _text(payload.get("command"), 500),
            _text(payload.get("cwd"), 500),
            "Terminal history",
            " ".join(filter(None, [status, _text(payload.get("command_sha256"), 100)])),
        )
    if kind == "automation_sessions":
        return SearchProjection(
            ResourceKind.TERMINAL_SESSION,
            f"{_text(payload.get('owner_kind'), 100) or 'Terminal'} session",
            status,
            "Terminal sessions",
            " ".join(
                filter(
                    None,
                    [
                        _text(payload.get("runtime_image"), 500),
                        _text(payload.get("runtime_digest"), 100),
                    ],
                )
            ),
        )
    if kind == "browser_sessions":
        raw_tabs = payload.get("tabs")
        tabs: list[object] = raw_tabs if isinstance(raw_tabs, list) else []
        tab_text = " ".join(
            filter(
                None,
                (
                    _text(tab.get("title"), 500) + " " + _safe_url(tab.get("url"))
                    for tab in tabs
                    if isinstance(tab, dict)
                ),
            )
        )
        return SearchProjection(
            ResourceKind.BROWSER_SESSION,
            _text(payload.get("name"), 500),
            status,
            "Browser sessions",
            tab_text[:8000],
        )
    if kind == "runs":
        return SearchProjection(
            ResourceKind.MISSION,
            _text(payload.get("objective"), 500) or "Mission",
            status,
            "Missions",
        )
    if kind == "operator_executions":
        return SearchProjection(
            ResourceKind.EXECUTION,
            f"{_text(payload.get('language'), 100) or 'Operator'} execution",
            status,
            "Executions",
            _text(payload.get("source_sha256"), 100),
        )
    if kind == "approvals":
        return SearchProjection(
            ResourceKind.APPROVAL,
            _text(payload.get("policy_rationale"), 500) or "Approval",
            status,
            "Approvals",
            " ".join(
                filter(
                    None,
                    [
                        _text(payload.get("risk_class"), 100),
                        _text(payload.get("target"), 500),
                    ],
                )
            ),
        )
    if kind == "action_intents":
        return SearchProjection(
            ResourceKind.RECEIPT,
            f"{_text(payload.get('action_id'), 100) or 'Device action'} receipt",
            status,
            "Action receipts",
            " ".join(
                filter(
                    None,
                    [
                        _text(payload.get("selected_device_id"), 200),
                        _text(payload.get("error"), 500),
                    ],
                )
            ),
        )
    return None


def _current_source(row: EntityRow) -> ColumnElement[bool]:
    return exists(
        select(EntityRow.id).where(
            EntityRow.id == row.id, EntityRow.revision == row.revision
        )
    )


async def _write_search_document(
    session: AsyncSession, row: EntityRow, document_id: str, values: dict[str, Any]
) -> None:
    """An older repair cannot insert over a newer edit or resurrect a deleted row."""

    from .projection_write import SearchProjectionWrite

    dialect = session.get_bind().dialect.name
    insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
    fields = {"id": document_id, **values}
    statement = insert(SearchDocumentRow).from_select(
        list(fields),
        select(
            *[
                literal(value, type_=SearchDocumentRow.__table__.c[key].type)
                for key, value in fields.items()
            ]
        ).where(_current_source(row)),
    )
    (
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[SearchDocumentRow.id],
                set_={key: getattr(statement.excluded, key) for key in values},
                where=SearchDocumentRow.revision <= statement.excluded.revision,
            ).execution_options(
                nebula_projection_write=SearchProjectionWrite(
                    row.id, row.revision, document_id, tuple(values.items())
                )
            )
        )
    )


async def upsert_search_document(session: AsyncSession, row: EntityRow) -> None:
    projection = project_search_document(row.kind, row.payload)
    if projection is None:
        if row.kind in INDEXED_ENTITY_KINDS:
            (
                await session.execute(
                    delete(SearchDocumentRow).where(
                        SearchDocumentRow.id == row.id,
                        SearchDocumentRow.revision <= row.revision,
                        _current_source(row),
                    )
                )
            )
        return
    values = dict(
        project_id=row.id if row.kind == "engagements" else row.engagement_id,
        resource_kind=projection.resource_kind.value,
        resource_id=row.id,
        revision=row.revision,
        label=projection.label or row.id,
        description=projection.description,
        breadcrumb=projection.breadcrumb,
        content=projection.content,
        updated_at=row.updated_at,
    )
    (await _write_search_document(session, row, row.id, values))
    if row.kind == "browser_sessions":
        tab_prefix = f"{row.id}::tab::"
        raw_tabs = row.payload.get("tabs")
        tabs: list[object] = raw_tabs if isinstance(raw_tabs, list) else []
        desired: set[str] = set()
        for tab in tabs:
            if not isinstance(tab, dict) or not tab.get("id"):
                continue
            tab_id = str(tab["id"])
            document_id = f"{tab_prefix}{tab_id}"
            desired.add(document_id)
            tab_values = dict(
                project_id=row.engagement_id,
                resource_kind=ResourceKind.BROWSER_TAB.value,
                resource_id=f"{row.id}/{tab_id}",
                revision=row.revision,
                label=_text(tab.get("title"), 500) or "Browser tab",
                description=_safe_url(tab.get("url")),
                breadcrumb="Browser tabs",
                content=_safe_url(tab.get("url")),
                updated_at=row.updated_at,
            )
            (await _write_search_document(session, row, document_id, tab_values))
        (
            await session.execute(
                delete(SearchDocumentRow).where(
                    SearchDocumentRow.id.like(f"{tab_prefix}%"),
                    SearchDocumentRow.id.not_in(desired),
                    SearchDocumentRow.revision <= row.revision,
                    _current_source(row),
                )
            )
        )


def projected_entity_rows() -> ColumnElement[bool]:
    """SQL predicate for the entity rows that own a search document.

    Temporary popup and side-chat sessions are indexed kinds but never projected
    (``project_search_document`` returns ``None``), so the stale-projection
    comparison has to leave them out or every search reads as a repair.
    """

    return and_(
        EntityRow.kind.in_(INDEXED_ENTITY_KINDS),
        or_(EntityRow.kind != "chat_sessions", not_temporary_chat_session()),
    )


# How many matches one search ranks and pages through.
MAX_SEARCH_CANDIDATES = 2_000


class SearchCursorError(ValueError):
    """The paging cursor a client sent is not one this search issued."""


def _escape_like(value: str) -> str:
    """``value`` for a LIKE pattern that uses a backslash as its escape."""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _decode_search_cursor(cursor: str | None) -> int:
    """Return the page offset a cursor encodes, rejecting anything else.

    Decoded on its own so that a ``ValueError`` raised later while building
    the page (a stale ``resource_kind`` in the projection, for example) is
    never reported to the operator as an invalid cursor.
    """

    if not cursor:
        return 0
    try:
        offset = int(base64.urlsafe_b64decode(cursor + "===").decode())
    except ValueError as exc:  # diagnostic-expected: a malformed cursor is the client's 422, not a Core fault.
        raise SearchCursorError("invalid search cursor") from exc
    if offset < 0:
        raise SearchCursorError("invalid search cursor")
    return offset


class FederatedSearch:
    def __init__(self, store: NebulaStore, actions: ActionRegistry) -> None:
        self.store = store
        self.actions = actions
        self._repair: asyncio.Task[bool] | None = None

    async def _repair_for_search(self) -> bool:
        """Repair a stale projection, waiting at most ``REPAIR_WAIT_SECONDS``.

        A large project's repair can take minutes. It keeps running in the
        background while this search answers from the current index and says
        the index is partial; the next search finds it done or still running.
        """
        repair = self._repair
        started = repair is None or repair.done()
        if repair is None or started:
            repair = self._repair = create_diagnostic_task(
                self.repair_stale_projection(),
                feature="projects",
                event_code="search.projection.repair_failed",
                failure_message="Repairing the search index stopped; the next search retries it.",
                name="nebula-search-projection-repair",
            )
        done, _ = await asyncio.wait({repair}, timeout=REPAIR_WAIT_SECONDS)
        if not done:
            return True
        repaired = bool(repair.result())
        # A search that joined another search's finished repair reads a
        # complete index; only the search that ran it reports the repair.
        return repaired if started else False

    async def repair_stale_projection(self) -> bool:
        async with self.store.search_projection_lock:
            return await self._repair_stale_projection()

    async def _repair_stale_projection(self) -> bool:
        async with self.store.database.session(bulk=True) as session:
            entity_signature = (
                await session.execute(
                    select(
                        func.count(EntityRow.id),
                        func.coalesce(func.sum(EntityRow.revision), 0),
                        func.max(EntityRow.updated_at),
                    ).where(projected_entity_rows())
                )
            ).one()
            document_signature = (
                await session.execute(
                    select(
                        func.count(SearchDocumentRow.id),
                        func.coalesce(func.sum(SearchDocumentRow.revision), 0),
                        func.max(SearchDocumentRow.updated_at),
                    ).where(SearchDocumentRow.id == SearchDocumentRow.resource_id)
                )
            ).one()
        if entity_signature == document_signature:
            return False
        # A project can hold millions of projected rows. Repair a bounded page
        # per transaction and yield between pages, so neither one transaction
        # nor this event loop is held for the whole table: other work of the
        # project, and the worker's lease renewal, run in between.
        repaired = await self._repair_stale_documents()
        return await self._remove_orphaned_documents() or repaired

    async def _repair_stale_documents(self) -> bool:
        repaired, cursor = False, ""
        while True:
            async with self.store.database.session(bulk=True) as session:
                window = (
                    await session.execute(
                        select(EntityRow.id, EntityRow.revision)
                        .where(projected_entity_rows(), EntityRow.id > cursor)
                        .order_by(EntityRow.id)
                        .limit(REPAIR_PAGE)
                    )
                ).all()
                if not window:
                    return repaired
                documents: dict[str, int] = {
                    document_id: revision
                    for document_id, revision in (
                        await session.execute(
                            select(
                                SearchDocumentRow.id, SearchDocumentRow.revision
                            ).where(
                                SearchDocumentRow.id.in_(
                                    [entity_id for entity_id, _ in window]
                                )
                            )
                        )
                    ).all()
                }
                stale = [
                    entity_id
                    for entity_id, revision in window
                    if documents.get(entity_id) != revision
                ]
                rows = (
                    list(
                        await session.scalars(
                            select(EntityRow).where(EntityRow.id.in_(stale))
                        )
                    )
                    if stale
                    else []
                )
                for row in rows:
                    await upsert_search_document(session, row)
                    repaired = True
            if len(window) < REPAIR_PAGE:
                return repaired
            cursor = window[-1][0]
            await asyncio.sleep(0)

    async def _remove_orphaned_documents(self) -> bool:
        repaired, cursor = False, ""
        while True:
            async with self.store.database.session(bulk=True) as session:
                documents = (
                    await session.execute(
                        select(SearchDocumentRow.id, SearchDocumentRow.revision)
                        .where(SearchDocumentRow.id > cursor)
                        .order_by(SearchDocumentRow.id)
                        .limit(REPAIR_PAGE)
                    )
                ).all()
                if not documents:
                    return repaired
                owners = {
                    document_id.split("::tab::", 1)[0] for document_id, _ in documents
                }
                rows = list(
                    await session.scalars(
                        select(EntityRow).where(
                            projected_entity_rows(), EntityRow.id.in_(owners)
                        )
                    )
                )
                row_ids = {row.id for row in rows}
                source_revisions = {row.id: row.revision for row in rows}
                for row in rows:
                    if row.kind == "browser_sessions":
                        raw_tabs = row.payload.get("tabs")
                        if isinstance(raw_tabs, list):
                            row_ids.update(
                                f"{row.id}::tab::{tab['id']}"
                                for tab in raw_tabs
                                if isinstance(tab, dict) and tab.get("id")
                            )
                for document_id, revision in documents:
                    if document_id in row_ids:
                        continue
                    owner_id = document_id.split("::tab::", 1)[0]
                    source = select(EntityRow.id).where(EntityRow.id == owner_id)
                    snapshot_revision = source_revisions.get(owner_id)
                    # New owners or tabs can commit after this page's source
                    # read. Delete only while that read still describes the owner.
                    if snapshot_revision is None:
                        still_orphaned = ~exists(source.where(projected_entity_rows()))
                    else:
                        still_orphaned = exists(
                            source.where(EntityRow.revision == snapshot_revision)
                        )
                    await session.execute(
                        delete(SearchDocumentRow).where(
                            SearchDocumentRow.id == document_id,
                            SearchDocumentRow.revision <= revision,
                            still_orphaned,
                        )
                    )
                    repaired = True
            if len(documents) < REPAIR_PAGE:
                return repaired
            cursor = documents[-1][0]
            await asyncio.sleep(0)

    async def search(
        self,
        *,
        query: str,
        active_project: str | None,
        scope: SearchScope,
        kinds: list[ResourceKind],
        cursor: str | None,
        limit: int,
        exclude_private_chats: bool = False,
    ) -> SearchResponse:
        offset = _decode_search_cursor(cursor)
        repaired = await self._repair_for_search()
        words = query.split()
        terms = [word.casefold() for word in words]
        async with self.store.database.session(bulk=True) as session:
            # Ranking needs these scalar projection fields, not 2,000 ORM
            # identities per request. Keep the same candidate bound and order.
            statement = select(
                *(
                    getattr(SearchDocumentRow, column.key)
                    for column in SearchDocumentRow.__table__.columns
                )
            )
            if exclude_private_chats:
                # Join the chat rather than test membership in a subquery: an
                # execution worker scopes a joined mapped entity to its own
                # project and refuses a project table seen only in a subquery.
                # EntityRow.id is the primary key, so the join adds no rows.
                statement = statement.outerjoin(
                    EntityRow,
                    and_(
                        EntityRow.id == SearchDocumentRow.resource_id,
                        EntityRow.kind == "chat_sessions",
                    ),
                ).where(
                    or_(
                        SearchDocumentRow.resource_kind
                        != ResourceKind.CONVERSATION.value,
                        and_(
                            EntityRow.id.is_not(None),
                            not_temporary_chat_session(),
                            func.coalesce(
                                EntityRow.payload["metadata"][
                                    "control_assistant"
                                ].as_boolean(),
                                False,
                            ).is_(False),
                        ),
                    )
                )
            if scope == SearchScope.ACTIVE:
                statement = statement.where(
                    or_(
                        SearchDocumentRow.project_id == active_project,
                        SearchDocumentRow.project_id.is_(None),
                    )
                )
            if kinds:
                statement = statement.where(
                    SearchDocumentRow.resource_kind.in_([kind.value for kind in kinds])
                )
            scoped = statement
            for word in words:
                # SQLite, and PostgreSQL under the C locale, lower only ASCII, and
                # no database folds as Python does ("ß" to "ss"). Lowering the word
                # as typed with the same SQL function always finds an exact name.
                forms = {word.lower(), word.casefold()}
                if not word.isascii():
                    forms.add(word)
                # The word is matched literally: "\\", "%" and "_" are LIKE syntax.
                patterns = [
                    func.lower(f"%{_escape_like(form)}%") for form in sorted(forms)
                ]
                statement = statement.where(
                    or_(
                        *(
                            func.lower(column).like(pattern, escape="\\")
                            for column in (
                                SearchDocumentRow.label,
                                SearchDocumentRow.description,
                                SearchDocumentRow.content,
                            )
                            for pattern in patterns
                        )
                    )
                )
            # The bound must keep the best matches: names first, then the active
            # project, then the newest. Sorting every match by all of that reads
            # each document's text for a common word, so read the groups one by
            # one. Only names need a full pass; the rest stop at the bound.
            label = func.lower(SearchDocumentRow.label)
            named = and_(
                true(),
                *(
                    label.like(func.lower(f"%{_escape_like(word)}%"), escape="\\")
                    for word in words
                ),
            )
            active = SearchDocumentRow.project_id == active_project
            newest = (SearchDocumentRow.updated_at.desc(), SearchDocumentRow.id)
            best_names = case(
                (label == func.lower(query), 0),
                (label.like(func.lower(f"{_escape_like(query)}%"), escape="\\"), 1),
                else_=2,
            )
            groups = [
                # A name that has every word needs no look at the text.
                scoped.where(named).order_by(
                    best_names, case((active, 0), else_=1), *newest
                )
            ]
            others = statement.where(~named)
            if active_project is not None:
                groups.append(others.where(active).order_by(*newest))
                others = others.where(
                    or_(
                        SearchDocumentRow.project_id.is_(None),
                        SearchDocumentRow.project_id != active_project,
                    )
                )
            groups.append(others.order_by(*newest))
            candidates: list[Row[Any]] = []
            for group in groups:
                remaining = MAX_SEARCH_CANDIDATES - len(candidates)
                if remaining <= 0:
                    break
                candidates.extend(await session.execute(group.limit(remaining)))
            project_names = {
                row.id: _text(row.payload.get("name"), 500)
                for row in (
                    await session.scalars(
                        select(EntityRow).where(EntityRow.kind == "engagements")
                    )
                )
            }

        def score(row: Row[Any]) -> float:
            label = row.label.casefold()
            exact = 1000 if query.casefold() == label else 0
            prefix = 300 if label.startswith(query.casefold()) else 0
            active = 50 if active_project and row.project_id == active_project else 0
            return float(
                exact
                + prefix
                + active
                + sum(40 if term in label else 10 for term in terms)
            )

        candidates.sort(
            key=lambda row: (-score(row), -row.updated_at.timestamp(), row.id)
        )
        page = candidates[offset : offset + limit]
        refs = [
            ResourceRef(
                project_id=row.project_id,
                kind=ResourceKind(row.resource_kind),
                id=row.resource_id,
                revision=row.revision,
            )
            for row in page
        ]
        page_actions = await self.actions.resolve_many(
            [ActionResolutionRequest(resources=[ref]) for ref in refs]
        )
        results: list[SearchResult] = []
        for row, ref, actions in zip(page, refs, page_actions, strict=True):
            results.append(
                SearchResult(
                    ref=ref,
                    project=project_names.get(
                        row.project_id or "",
                        "Library" if row.project_id is None else row.project_id,
                    ),
                    label=row.label,
                    description=row.description,
                    snippet=row.content[:300],
                    breadcrumb=row.breadcrumb,
                    updated_at=row.updated_at,
                    score=score(row),
                    actions=actions,
                )
            )
        next_cursor = None
        if offset + limit < len(candidates):
            next_cursor = (
                base64.urlsafe_b64encode(str(offset + limit).encode())
                .decode()
                .rstrip("=")
            )
        return SearchResponse(
            items=results, next_cursor=next_cursor, partial_index=repaired
        )
