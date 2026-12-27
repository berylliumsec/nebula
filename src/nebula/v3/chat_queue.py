"""Durable, revisioned follow-ups dispatched by Core rather than a browser tab."""

from __future__ import annotations
import asyncio
import json
from hashlib import sha256
from uuid import uuid4
from fastapi import APIRouter, Request, Response, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, literal, select
from .chat_assistant_config import chat_request_settings
from .runtime_holds import routable, unavailable_detail
from .runtime_switching import FOLLOWS_CHAT_SETTINGS
from .stored_entities import decode_stored
from .project_hold_gate import active_hold, held_detail, is_held
from .async_utils import cancel_and_join
from .chat import (
    ChatCompletionRequest,
    ChatHistoryConflict,
    core_resumes_turn,
    recovery_attempt_failed,
    unarchive_chat_session,
)
from .browser_companion import BrowserCompanion
from .browser_engine import BrowserEngineRegistry
from .harnesses import (
    HarnessConfigurationError,
    HarnessError,
    HarnessSkillInvocation,
)
from .chat_turn_headers import latest_turn_header, turn_header
from .conditional_reads import conditional, content_etag, revision_etag
from .database import EntityRow, database_unavailable
from .domain import (
    ChatAgentMessage,
    ChatAgentMessageStatus,
    ChatGoal,
    ChatQueue,
    ChatSession,
    ChatBackend,
    ChatTurn,
    Engagement,
    HarnessProfile,
    ProviderProfile,
    PairedDeviceSession,
    utc_now,
)
from .storage import ConflictError, NotFoundError, readable_entities
from .diagnostics import record_caught_exception, create_diagnostic_task

TERMINAL = {"complete", "failed", "cancelled", "interrupted"}
EDITABLE = {"queued", "needs_review"}
RECOVERY_WAIT_DETAIL = (
    "Waiting for Core to resume the interrupted response before this message. "
    "Stop that response to send this one now"
)
# Follow-up item states after which Core never reads the request again.
RETIRED_ITEM_STATUSES = {"complete", "cancelled"}
# Settled follow-ups kept, without their request bodies, so a replayed enqueue
# of the same idempotency key is still recognized and the transcript can link
# a recent item to its turn. Older settled items are dropped.
RETAINED_SETTLED_ITEMS = 20
# Follow-up dispatch is driven by events. Every queue write and turn change a
# project's queues depend on is made by the worker that owns the project,
# through its store, which signals each unit of work as it ends. A queue write
# wakes the dispatcher at once; a turn starting, ending or changing status wakes
# it only for a conversation whose queue waits on that turn. While a queue waits
# on a running response the dispatcher also rechecks at the old half-second
# cadence. Otherwise a safety pass rereads queue versions, so liveness never
# rests on a signal alone.
ACTIVE_POLL_SECONDS = 0.5
SAFETY_POLL_SECONDS = 30.0
# Lets one burst of writes (a claim, then its linked turn) share one pass.
WAKE_COALESCE_SECONDS = 0.05
FAILURE_RETRY_MAX_SECONDS = 5.0
# A follow-up whose dispatch keeps losing a readable database goes to review.
MAX_UNDISPATCHED_RETRIES = 5
# A sent follow-up whose response waits on one of these rests until it changes.
RESTING_TURNS = {"waiting_approval", "waiting_callback"}


def _request_digest(request: object) -> str | None:
    if request is None:
        return None
    encoded = json.dumps(
        request, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(encoded.encode()).hexdigest()


def _item_request_digest(item: dict) -> str | None:
    return item.get("request_digest") or _request_digest(item.get("original_request"))


def retire_settled_items(items: list[dict]) -> list[dict]:
    """Bound a queue's history: settled items lose their bodies, then the oldest go.

    A completed or cancelled follow-up is never dispatched, edited or retried
    again; its request and original request (the whole message and selected
    context) only kept growing the row that browsers poll every two seconds and
    the worker reads every half second. Undispatched, sending and reviewable
    items are always kept whole.
    """

    settled = [
        index
        for index, item in enumerate(items)
        if item.get("status") in RETIRED_ITEM_STATUSES
    ]
    dropped = set(settled[: max(0, len(settled) - RETAINED_SETTLED_ITEMS)])
    retained: list[dict] = []
    for index, item in enumerate(items):
        if index in dropped:
            continue
        if item.get("status") in RETIRED_ITEM_STATUSES and (
            "request" in item or "original_request" in item
        ):
            digest = _item_request_digest(item)
            item = {
                key: value
                for key, value in item.items()
                if key not in {"request", "original_request"}
            }
            if digest:
                item["request_digest"] = digest
        retained.append(item)
    return retained


def queue_is_dormant(queue: ChatQueue, *, reviews_resting: bool = False) -> bool:
    """True when ``step`` cannot act on this queue until the queue itself changes.

    This mirrors ``step``: it reads other records only for a reviewed item
    linked to a turn, a claiming or sending item, or the latest turn when the
    next editable item is ready to dispatch. Otherwise nothing but a write to
    the queue (which bumps its revision) can give it work.

    With ``reviews_resting``, a reviewed item linked to a turn does not count:
    ``step`` settles it only once that turn's status changes, which is chat
    activity in the conversation rather than time passing.
    """

    if any(
        item["status"] in {"claiming", "sending"}
        or (
            item["status"] == "needs_review"
            and item.get("turn_id")
            and not reviews_resting
        )
        for item in queue.items
    ):
        return False
    if queue.paused:
        return True
    ready = next((item for item in queue.items if item["status"] in EDITABLE), None)
    return ready is None or ready["status"] == "needs_review"


def _ready_item(queue: ChatQueue) -> dict | None:
    """The next follow-up ``step`` would dispatch once the latest turn ends."""

    if queue.paused:
        return None
    ready = next((item for item in queue.items if item["status"] in EDITABLE), None)
    return ready if ready is not None and ready["status"] == "queued" else None


def follow_up_goes_first(queue: ChatQueue) -> bool:
    """Whether a follow-up owns the next turn: one is being sent or can be.

    One behind a follow-up that needs review does not: nothing sends it until
    the operator has decided, so other work must not wait for it.
    """

    return _ready_item(queue) is not None or (
        not queue.paused
        and any(item["status"] in {"claiming", "sending"} for item in queue.items)
    )


async def follow_up_ready(store, session_id: str) -> bool:
    """Whether a follow-up waits for this conversation's current response to end."""

    try:
        queue = await store.get(ChatQueue, "chat-queue-" + session_id)
    except (
        NotFoundError
    ):  # diagnostic-expected: a conversation without a queue has no follow-up
        return False
    if _ready_item(queue) is None:
        return False
    received = await _received_message_wakes(store, queue)
    if received:
        # step drops these; they must not end a wait meanwhile.
        items = [item for item in queue.items if item["id"] not in received]
        queue = queue.model_copy(update={"items": items})
    return _ready_item(queue) is not None


async def _received_message_wakes(store, queue: ChatQueue) -> set[str]:
    """Queued Butler wakes whose peer message a turn has already received."""

    received = set()
    for item in queue.items:
        key = str(item.get("key") or "")
        if item["status"] != "queued" or not key.startswith(MESSAGE_WAKE_KEY_PREFIX):
            continue
        if item.get("sent_before"):
            # The turn that received it was cut off by Core's stop.
            continue
        try:
            message = await store.get(
                ChatAgentMessage, key.removeprefix(MESSAGE_WAKE_KEY_PREFIX)
            )
        except (
            NotFoundError
        ):  # diagnostic-expected: the wake carries the message itself
            continue
        if message.status == ChatAgentMessageStatus.DELIVERED:
            received.add(item["id"])
    return received


async def follow_up_blocker(store, session: ChatSession) -> str | None:
    """Why Core starts no queued follow-up here until someone acts, else None."""

    hold = await active_hold(store, session.engagement_id, session.id)
    if hold is not None:
        return held_detail(hold)
    try:
        queue = await store.get(ChatQueue, "chat-queue-" + session.id)
    except (
        NotFoundError
    ):  # diagnostic-expected: a conversation without a queue has nothing paused
        return None
    if queue.paused:
        return "Its follow-up queue is paused until the operator resumes it"
    ready = next((item for item in queue.items if item["status"] in EDITABLE), None)
    if ready is not None and ready["status"] == "needs_review":
        return "An earlier follow-up in its queue waits for the operator's review"
    return None


# The runtime fields a queued follow-up was authorized under. A change to any
# of these parks it for review: the model or provider, its credentials, what
# it may do (permissions, privacy, native tools) and how it runs. Everything
# else a profile records, such as health, session and turn evidence from each
# run, discovered models and timestamps, is bookkeeping and leaves it queued.
_HARNESS_AUTHORIZATION = (
    "kind",
    "connection_mode",
    "transport",
    "executable",
    "home_directory",
    "endpoint",
    "auth_mode",
    "secret_ref",
    "default_model",
    "permission_mode",
    "enabled",
    "privacy",
    "native_capabilities",
)
_PROVIDER_AUTHORIZATION = (
    "provider_type",
    "endpoint",
    "enabled",
    "is_local",
    "secret_ref",
    "openrouter_management_secret_ref",
    "model_allowlist",
    "capabilities",
    "privacy",
)


def runtime_authorization(profile: HarnessProfile | ProviderProfile) -> str:
    """Digest the security-relevant runtime fields of a provider or harness."""

    data = profile.model_dump(mode="json")
    if isinstance(profile, HarnessProfile):
        selected = {key: data.get(key) for key in _HARNESS_AUTHORIZATION}
    else:
        selected = {key: data.get(key) for key in _PROVIDER_AUTHORIZATION}
        selected["default_model"] = profile.metadata.get("default_model")
        # Whether a model may run tools, not when it was last checked.
        selected["verifications"] = {
            model: verification.status.value
            for model, verification in sorted(profile.capability_verifications.items())
        }
    encoded = json.dumps(selected, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


def _authorization_unchanged(
    item: dict, profile: HarnessProfile | ProviderProfile
) -> bool:
    expected = item.get("profile_authorization")
    if expected is None:
        # Saved before authorization was digested: any revision change parks.
        return profile.revision == item["profile_revision"]
    return runtime_authorization(profile) == expected


async def link_queue_turn(transaction, claim, turn_id, harness_turn_id=None):
    """Called inside the same transaction that persists the new turn.

    The queue is read again here and the claimed item is checked on that
    read: still claiming, queue not paused, runtime authorization and device
    unchanged. The write is guarded by that read's revision, not the claim's,
    so an operator enqueueing another follow-up meanwhile does not send this
    one to review.
    """
    if claim is None:
        return
    queue_id, _claimed_revision, item_id = claim
    from .domain import ChatQueue

    row = await transaction.session.get(EntityRow, queue_id)
    if row is None:
        raise ConflictError("Follow-up queue was removed")
    queue = decode_stored(ChatQueue, row.payload)
    items = [dict(item) for item in queue.items]
    item = next((item for item in items if item["id"] == item_id), None)
    if item is None or item["status"] != "claiming" or queue.paused:
        raise ConflictError("Follow-up changed before dispatch")
    request = item["request"]
    profile_id = (
        request.get("harness_profile_id")
        if request["backend"] == "harness"
        else request.get("provider_id")
    )
    profile_row = await transaction.session.get(EntityRow, profile_id)
    if (
        not profile_row
        or not profile_row.payload.get("enabled")
        or profile_row.kind
        not in {HarnessProfile.entity_kind, ProviderProfile.entity_kind}
        or not _authorization_unchanged(
            item,
            decode_stored(
                (
                    HarnessProfile
                    if profile_row.kind == HarnessProfile.entity_kind
                    else ProviderProfile
                ),
                {**profile_row.payload, "revision": profile_row.revision},
            ),
        )
    ):
        raise ConflictError("Runtime authorization changed during preparation")
    if item.get("device_id"):
        device_row = await transaction.session.get(EntityRow, item["device_id"])
        if device_row is None:
            raise ConflictError("Authorizing device was removed")
        device = decode_stored(PairedDeviceSession, device_row.payload)
        now = utc_now()
        if (
            device.revoked_at
            or device.idle_expires_at <= now
            or device.absolute_expires_at <= now
        ):
            raise ConflictError("Authorizing device expired during preparation")
    item.update(status="sending", turn_id=turn_id, harness_turn_id=harness_turn_id)
    (
        await transaction.update(
            ChatQueue, queue_id, {"items": items}, expected_revision=row.revision
        )
    )


# Keys of Butler monitor checks (butler_monitors.WAKE_KEY_PREFIX).
MONITOR_WAKE_KEY_PREFIX = "butler-monitor-wake:"
# The wakes among them that carry one peer message, whose id ends the key
# (butler_monitors.MESSAGE_KEY_PREFIX).
MESSAGE_WAKE_KEY_PREFIX = MONITOR_WAKE_KEY_PREFIX + "message:"
# Keys of Butler's checks of a reply's promised steps
# (butler_monitors.PROMISE_KEY_PREFIX).
PROMISE_WAKE_KEY_PREFIX = MONITOR_WAKE_KEY_PREFIX + "promise:"
OFFERED_AGAIN_NOTE = (
    "\n\nCore stopped during the first try of this check, so it is offered once "
    "more. That try may already have acted: look at what is done before "
    "repeating a step."
)


class QueueWrite(BaseModel):
    expected_revision: int = Field(ge=0)
    action: str = Field(
        pattern=r"^(enqueue|edit|remove|reorder|pause|resume|clear|retry|interrupt)$"
    )
    item_id: str | None = Field(default=None, max_length=200)
    idempotency_key: str | None = Field(default=None, max_length=200)
    request: ChatCompletionRequest | None = None
    order: list[str] = Field(default_factory=list, max_length=20)
    paused: bool = False
    first: bool = False
    # Send this follow-up next and move on from the response the operator is
    # stopping, instead of holding the queue for review once it is cancelled.
    interrupt: bool = False
    imported_uncertain: bool = False


class ChatQueueService:
    def __init__(self, store, chat, harness):
        self.store, self.chat, self.harness = store, chat, harness
        self.task = None
        # Item ids whose dispatch this process is running right now. A "claiming"
        # row outside this set has no owner: its failure review lost a revision
        # race, or Core restarted mid-dispatch.
        self._inflight = set()
        # Claims this process made; any other claim is an earlier Core's.
        self._claimed = set()
        # Item id -> dispatches of it that lost the database before its turn.
        self._undispatched = {}
        # Queue id -> revision at which ``step`` found nothing to act on.
        self._dormant = {}
        # Queue id -> (revision, session id) whose open work waits only for a
        # turn of its conversation to change status: a review linked to a turn,
        # or a follow-up behind a response (its own or the conversation's latest)
        # that waits for an approval or callback. Chat activity in that
        # conversation or a safety pass rereads it.
        self._parked = {}
        # Session id -> latest turn header ``step`` read during this pass.
        self._latest_seen = {}
        # Conversations whose queue waits on a running response.
        self._watched = set()
        # Conversations with chat activity during the current pass.
        self._pass_activity = None
        self._wake = asyncio.Event()
        # Set by shutdown: ends the loop even if its cancellation is swallowed
        # in SQL (Python 3.11 wait_for in the pool checkout) and keeps a
        # stopping Core from dispatching another follow-up.
        self._stopping = False
        store.on_follow_up_change(self._signal)

    def _signal(self, queue_written, sessions):
        """A unit of work ended: wake for queue writes and waited-on turns."""
        if self._pass_activity is not None:
            self._pass_activity.update(sessions)
        if queue_written or self._reopen(sessions) or sessions & self._watched:
            self._wake.set()

    def _reopen(self, sessions):
        stale = [key for key, seen in self._parked.items() if seen[1] in sessions]
        for key in stale:
            del self._parked[key]
        return bool(stale)

    async def get(self, session_id):
        session = await self.store.get(ChatSession, session_id)
        try:
            return await self.store.get(ChatQueue, "chat-queue-" + session_id)
        except NotFoundError:  # diagnostic-expected: optional or removed historical record remains unavailable
            return ChatQueue(
                id="chat-queue-" + session_id,
                session_id=session_id,
                engagement_id=session.engagement_id,
            )

    async def exists(self, session_id):
        try:
            (await self.store.get(ChatQueue, "chat-queue-" + session_id))
            return True
        except NotFoundError:  # diagnostic-expected: optional or removed historical record remains unavailable
            return False

    async def latest_turn(self, session_id):
        """The conversation's newest turn, as a header: the worker asks every
        half second and needs only its identity and status."""
        with self.store.database.read_only():
            async with self.store.database.session() as database:
                latest = await latest_turn_header(database, session_id)
        self._latest_seen[session_id] = latest
        return latest

    async def turn(self, session_id, turn_id):
        with self.store.database.read_only():
            async with self.store.database.session() as database:
                header = await turn_header(database, session_id, turn_id)
        if header is None:
            raise NotFoundError(f"chat turn not found: {turn_id}")
        return header

    async def _with_chat_settings(self, item: dict) -> dict:
        """This item with its request on the conversation's current settings."""

        saved = item["request"]
        session = await self.store.get(ChatSession, saved["session_id"])
        request = ChatCompletionRequest.model_validate(
            {**saved, **await chat_request_settings(self.store, session)}
        )
        current = request.model_dump(mode="json")
        if current == saved:
            return item
        item = {**item, "request": current}
        runtime = ("backend", "harness_profile_id", "provider_id")
        if any(current[key] != saved.get(key) for key in runtime):
            # The switch that moved the conversation authorized this runtime.
            # An unchanged one keeps the authorization the message was queued
            # under, so a later change to it still goes to review.
            harness = request.backend == ChatBackend.HARNESS
            profile = await self.store.get(
                HarnessProfile if harness else ProviderProfile,
                request.harness_profile_id if harness else request.provider_id,
            )
            item.update(
                profile_revision=profile.revision,
                profile_authorization=runtime_authorization(profile),
            )
        return item

    async def _apply_waiting_settings(self, session_id: str) -> None:
        """Apply settings that waited for this conversation to become idle.

        A switch that must still wait (for subagents when it changes account,
        the operator's own follow-ups or a review) stays saved and does not hold the message.
        """

        switcher = self.store.runtime_switch_service
        if switcher is None:
            return
        for _ in range(3):
            session = await self.store.get(ChatSession, session_id)
            pending = session.metadata.get("pending_runtime_switch")
            if (
                not isinstance(pending, dict)
                or pending.get("status") != "waiting_for_idle"
                or await switcher.reason(session, pending["binding"])
            ):
                return
            # None here means another write won the revision; read it again.
            if await switcher.settle(session_id) is not None:
                return

    async def write(
        self, session_id, body, device_id=None, *, follows_chat_settings=False
    ):
        session = await self.store.get(ChatSession, session_id)
        project_workspace_path = (
            await self.store.get(Engagement, session.engagement_id)
        ).workspace_path
        present = await self.exists(session_id)
        queue = await self.get(session_id)
        items = [dict(item) for item in queue.items]
        if body.action == "enqueue" and body.idempotency_key:
            previous = next(
                (item for item in items if item.get("key") == body.idempotency_key),
                None,
            )
            if previous:
                expected = (
                    body.request.model_dump(mode="json") if body.request else None
                )
                # A settled item keeps only its request digest.
                if _item_request_digest(previous) != _request_digest(expected):
                    raise ConflictError(
                        "This follow-up key was already used for different content"
                    )
                return queue
        if body.expected_revision != (queue.revision if present else 0):
            raise ConflictError(
                "Queue changed on another device. Reload it before reapplying your edit"
            )
        changes = {}
        if body.action in {"enqueue", "edit"}:
            request = body.request
            edited = next(
                (
                    item
                    for item in items
                    if body.action == "edit" and item["id"] == body.item_id
                ),
                None,
            )
            if request is not None and edited and edited.get(FOLLOWS_CHAT_SETTINGS):
                # New words leave Butler's message on the chat's settings;
                # choosing other settings makes them the message's own.
                sent = request.model_dump(mode="json")
                follows_chat_settings = {**sent, "messages": None} == {
                    **edited["request"],
                    "messages": None,
                }
                if follows_chat_settings:
                    refreshed = await self._with_chat_settings({"request": sent})
                    request = ChatCompletionRequest.model_validate(refreshed["request"])
            if (
                request is None
                or len(request.messages) != 1
                or request.messages[0].role.value != "user"
            ):
                raise HTTPException(422, "A follow-up requires one user message")
            if (
                request.session_id != session_id
                or request.engagement_id != session.engagement_id
                or request.backend != session.backend
            ):
                raise HTTPException(
                    422, "Follow-up must use this conversation and project"
                )
            if (
                session.metadata.get("control_assistant") is True
            ) != request.control_assistant:
                raise HTTPException(
                    422,
                    "Butler conversation and follow-up must use the same assistant mode",
                )
            expected_profile = (
                session.harness_profile_id
                if session.backend == ChatBackend.HARNESS
                else session.provider_profile_id
            )
            actual_profile = (
                request.harness_profile_id
                if session.backend == ChatBackend.HARNESS
                else request.provider_id
            )
            # A harness follow-up carries the model picked for its own turn and
            # Core moves the vendor session over when it differs. A provider
            # conversation switches model on its own, before anything is queued.
            if actual_profile != expected_profile or (
                session.backend != ChatBackend.HARNESS
                and request.model != session.model
            ):
                raise HTTPException(
                    422, "Follow-up cannot change the conversation runtime"
                )
            profile = await self.store.get(
                HarnessProfile
                if session.backend == ChatBackend.HARNESS
                else ProviderProfile,
                expected_profile,
            )
            if not routable(profile):
                raise HTTPException(
                    409, unavailable_detail(profile, "The selected runtime")
                )
            if request.backend == ChatBackend.HARNESS and any(
                block.type != "text" for block in request.messages[0].content_blocks
            ):
                raise HTTPException(
                    422,
                    "This harness queue accepts text and selected context. Image submission is not advertised by its chat path.",
                )
            payload = {
                "request": request.model_dump(mode="json"),
                "profile_revision": profile.revision,
                "profile_authorization": runtime_authorization(profile),
                "device_id": device_id,
                # The saved request lists every field, so an explicitly empty
                # hook choice would otherwise read as none made.
                "hooks_chosen": "hook_ids" in request.model_fields_set,
                FOLLOWS_CHAT_SETTINGS: follows_chat_settings,
            }
            if body.action == "enqueue":
                if not body.idempotency_key:
                    raise HTTPException(422, "An idempotency key is required")
                if (
                    sum(
                        item["status"] not in {"complete", "cancelled"}
                        for item in items
                    )
                    >= 20
                ):
                    raise ConflictError(
                        "The queue is full; remove a follow-up before adding another"
                    )
                item = {
                    "id": str(uuid4()),
                    "key": body.idempotency_key,
                    "original_request": request.model_dump(mode="json"),
                    "status": "queued",
                    "created_at": utc_now().isoformat(),
                    **payload,
                }
                if body.first or body.interrupt:
                    items.insert(0, item)
                else:
                    items.append(item)
                # A user explicitly enqueueing while idle authorizes moving on from a previous failure.
                latest = await self.latest_turn(session_id)
                if latest and (latest.status in TERMINAL or body.interrupt):
                    changes["resume_after_turn_id"] = latest.id
                if body.interrupt:
                    changes["paused"] = False
                    changes["send_now_item_id"] = item["id"]
                elif not present or body.paused or body.imported_uncertain:
                    changes["paused"] = body.paused or body.imported_uncertain
                if body.imported_uncertain:
                    item.update(
                        status="needs_review",
                        detail="Imported browser delivery is uncertain. Inspect the conversation before retrying.",
                    )
            else:
                item = next(
                    (item for item in items if item["id"] == body.item_id), None
                )
                if item is None or item["status"] not in EDITABLE:
                    raise ConflictError("Only undispatched follow-ups can be edited")
                item.update(payload)
        elif body.action in {"pause", "resume"}:
            changes["paused"] = body.action == "pause"
            latest = await self.latest_turn(session_id)
            if body.action == "resume":
                changes["resume_after_turn_id"] = latest.id if latest else None
        elif body.action in {"remove", "clear"}:
            for item in items:
                if body.action == "clear" or item["id"] == body.item_id:
                    if item["status"] in EDITABLE or (
                        item["status"] == "claiming"
                        and item["id"] not in self._inflight
                    ):
                        # An unowned claim is safe to drop: link_queue_turn refuses
                        # a claim that is no longer "claiming".
                        item["status"] = "cancelled"
                    elif body.action == "remove":
                        raise ConflictError(
                            "This follow-up is being dispatched"
                            if item["status"] == "claiming"
                            else "This follow-up has already been dispatched"
                        )
        elif body.action == "interrupt":
            # "Send now" on a waiting follow-up: it goes first and the queue
            # moves on from the response the operator stops for it.
            item = next((item for item in items if item["id"] == body.item_id), None)
            if item is None or item["status"] != "queued":
                raise ConflictError("Only a waiting follow-up can be sent now")
            items.remove(item)
            first = next(
                (index for index, row in enumerate(items) if row["status"] in EDITABLE),
                len(items),
            )
            items.insert(first, item)
            changes["send_now_item_id"] = item["id"]
            latest = await self.latest_turn(session_id)
            changes["paused"] = False
            changes["resume_after_turn_id"] = latest.id if latest else None
        elif body.action == "reorder":
            editable = [item for item in items if item["status"] in EDITABLE]
            if len(body.order) != len(editable) or set(body.order) != {
                item["id"] for item in editable
            }:
                raise ConflictError("Queue order is stale; reload before reordering")
            by_id = {item["id"]: item for item in editable}
            items = [item for item in items if item["status"] not in EDITABLE] + [
                by_id[key] for key in body.order
            ]
        elif body.action == "retry":
            item = next((item for item in items if item["id"] == body.item_id), None)
            if not item or item["status"] != "needs_review":
                raise ConflictError("Only a reviewed failed follow-up can be retried")
            if (
                sum(row["status"] not in {"complete", "cancelled"} for row in items)
                >= 20
            ):
                raise ConflictError("Remove a follow-up first")
            item["status"] = "cancelled"
            retry = {
                key: value
                for key, value in item.items()
                if key not in {"turn_id", "harness_turn_id", "detail"}
            }
            retry.update(
                id=str(uuid4()),
                key=str(uuid4()),
                status="queued",
                replaces_id=item["id"],
                device_id=device_id,
            )
            items.append(retry)
            changes["paused"] = True
        changes["items"] = retire_settled_items(items)
        async with self.store.transaction(immediate=True) as transaction:
            (
                await transaction.assert_project_workspace(
                    session.engagement_id, project_workspace_path
                )
            )
            if present:
                return await transaction.update(
                    ChatQueue,
                    queue.id,
                    changes,
                    expected_revision=body.expected_revision,
                )
            return await transaction.add(queue.model_copy(update=changes))

    async def review(
        self, queue, item_id, detail, *, failed_turn_id=None, core_stopped=False
    ):
        items = [dict(item) for item in queue.items]
        changes = {}
        for item in items:
            if item["id"] != item_id:
                continue
            key = str(item.get("key") or "")
            if (
                core_stopped
                and key.startswith((PROMISE_WAKE_KEY_PREFIX, MESSAGE_WAKE_KEY_PREFIX))
                and not item.get("offered_again")
            ):
                # No monitor offers these again, so the queue does, once.
                self._offer_again(item, sent=failed_turn_id is not None)
                if failed_turn_id:
                    changes["resume_after_turn_id"] = failed_turn_id
            elif key.startswith(MONITOR_WAKE_KEY_PREFIX):
                # A Butler monitor check is Core's, not the operator's: it never
                # pauses the operator's queue. The monitor offers it again.
                item.update(status="cancelled", detail=detail, dispatch_failed=True)
                if failed_turn_id:
                    # Nor does its failed response hold the operator's next one.
                    changes["resume_after_turn_id"] = failed_turn_id
            else:
                item.update(status="needs_review", detail=detail)
                changes["paused"] = True
        return await self.store.update(
            ChatQueue,
            queue.id,
            {"items": items, **changes},
            expected_revision=queue.revision,
        )

    @staticmethod
    def _offer_again(item: dict, *, sent: bool) -> None:
        item.update(
            status="queued", turn_id=None, harness_turn_id=None, offered_again=True
        )
        if sent:
            item["sent_before"] = True
            request = dict(item["request"])
            *earlier, last = request["messages"]
            request["messages"] = [
                *earlier,
                {**last, "content": last["content"] + OFFERED_AGAIN_NOTE},
            ]
            item["request"] = request

    async def authorization_valid(self, item):
        device_id = item.get("device_id")
        if device_id:
            device = await self.store.get(PairedDeviceSession, device_id)
            now = utc_now()
            if (
                device.revoked_at
                or device.idle_expires_at <= now
                or device.absolute_expires_at <= now
            ):
                raise ConflictError(
                    "The device that authorized this follow-up has expired or was revoked"
                )
        request = ChatCompletionRequest.model_validate(item["request"])
        profile = await self.store.get(
            HarnessProfile
            if request.backend == ChatBackend.HARNESS
            else ProviderProfile,
            request.harness_profile_id
            if request.backend == ChatBackend.HARNESS
            else request.provider_id,
        )
        if not routable(profile) or not _authorization_unchanged(item, profile):
            raise ConflictError(
                "Runtime configuration changed. Review and edit the follow-up before resuming"
            )
        return request

    async def _requeue_claim(self, queue_id, item_id):
        """Return an unlinked claim to the queue so the next poll retries it."""
        for _ in range(3):
            current = await self.store.get(ChatQueue, queue_id)
            items = [dict(row) for row in current.items]
            row = next((row for row in items if row["id"] == item_id), None)
            if row is None or row["status"] != "claiming":
                return
            row["status"] = "queued"
            try:
                (
                    await self.store.update(
                        ChatQueue,
                        current.id,
                        {"items": items},
                        expected_revision=current.revision,
                    )
                )
                return
            except (
                ConflictError
            ):  # diagnostic-expected: reread the queue and retry the requeue
                continue

    async def _requeue_undispatched(self, queue_id, item_id) -> bool:
        """Queue a claim again whose dispatch lost the database.

        The turn and its link are one transaction, so an item that is still
        claiming has no response. False leaves the item to the caller.
        """
        if self._undispatched.get(item_id, 0) > MAX_UNDISPATCHED_RETRIES:
            return False
        await self._requeue_claim(queue_id, item_id)
        current = await self.store.get(ChatQueue, queue_id)
        return any(
            row["id"] == item_id and row["status"] in EDITABLE for row in current.items
        )

    async def _core_resumes(self, header) -> bool:
        """Whether Core still resumes this interrupted response by itself.

        It has not stopped or failed then, only paused: the follow-ups behind
        it wait for its real end. Once an attempt failed, none may ever
        succeed (its provider is gone, say), so they are offered for review
        like those behind any response that stopped.
        """
        if (
            header.status != "interrupted"
            or header.backend != ChatBackend.PROVIDER.value
        ):
            return False
        turn = await self.store.get(ChatTurn, header.id)
        goal = await self.store.get(ChatGoal, turn.goal_id) if turn.goal_id else None
        return core_resumes_turn(turn, goal) and not recovery_attempt_failed(turn)

    async def _explain_wait(self, queue, waiting: bool):
        """Say on the next follow-up, and only there, that it waits for Core's
        recovery, or on none."""
        if waiting and queue.paused:
            return queue
        items = [dict(row) for row in queue.items]
        first = next((row for row in items if row["status"] in EDITABLE), None)
        for row in items:
            if row.get("detail") == RECOVERY_WAIT_DETAIL:
                del row["detail"]
        if waiting and first is not None and first["status"] == "queued":
            first["detail"] = RECOVERY_WAIT_DETAIL
        if items == queue.items:
            return queue
        return await self.store.update(
            ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
        )

    async def _never_reached_vendor(self, turn) -> bool:
        if turn.backend != ChatBackend.HARNESS.value or turn.status != "interrupted":
            return False
        return await self.harness.never_reached_vendor(
            await self.store.get(ChatTurn, turn.id)
        )

    async def _stopped_by_core(self, turn) -> bool:
        if turn.backend != ChatBackend.HARNESS.value or turn.status != "interrupted":
            return False
        return await self.harness.stopped_by_core(
            await self.store.get(ChatTurn, turn.id)
        )

    async def _requeue_unsent(self, queue, item_id, turn_id):
        items = [dict(item) for item in queue.items]
        item = next(item for item in items if item["id"] == item_id)
        item.update(status="queued", turn_id=None, harness_turn_id=None)
        await self.store.update(
            ChatQueue,
            queue.id,
            # The unsent response must not hold its own follow-up for review.
            {"items": items, "resume_after_turn_id": turn_id},
            expected_revision=queue.revision,
        )

    async def _session_busy(self, session_id, seen):
        """True when a response the drainer did not start now occupies the session."""
        current = await self.latest_turn(session_id)
        if current is None:
            return False
        if seen is None or current.id != seen.id:
            return True
        return current.status not in TERMINAL

    async def _bind_browser(self, request):
        """Attach the follow-up's browser to its chat, as a direct Send does.

        Done before the turn is saved: a browser that cannot be attached then
        leaves the message in the queue, not a turn that nothing drives.
        """

        browsers = {
            item.source_id
            for item in request.context_attachments
            if item.source_kind == "browser_companion" and item.source_id
        }
        if len(browsers) > 1:
            raise HarnessConfigurationError(
                "Attach one browser session per conversation."
            )
        for browser in browsers:
            try:
                await BrowserCompanion(self.store, BrowserEngineRegistry()).bind(
                    browser, request.session_id
                )
            except (ValueError, NotFoundError) as exc:
                raise HarnessConfigurationError(
                    f"The attached browser is unavailable. {exc}"
                ) from exc

    async def _review_failed_dispatch(self, queue_id, item_id, exc):
        record_caught_exception(
            "chat",
            "chat.queue.dispatch_failed",
            "A queued follow-up could not be dispatched",
            exc,
            stage="queue",
            operation_failed=True,
        )
        if database_unavailable(exc):
            # While the database is still away this raises; ``step`` then
            # returns the claim to the queue once it can be read again.
            self._undispatched[item_id] = self._undispatched.get(item_id, 0) + 1
            if await self._requeue_undispatched(queue_id, item_id):
                return
        self._undispatched.pop(item_id, None)
        current = await self.store.get(ChatQueue, queue_id)
        # Harness errors are written for the operator; others stay in diagnostics.
        reason = str(exc).strip().rstrip(".")[:500]
        cause = f": {reason}" if isinstance(exc, HarnessError) and reason else ""
        (
            await self.review(
                current,
                item_id,
                f"Follow-up could not be dispatched{cause}. Inspect the conversation before retrying",
            )
        )

    def wake_after_hold(self):
        """Read every queue again now that a project hold was released."""

        self._parked.clear()
        self._dormant.clear()
        self._wake.set()

    async def step(self, queue, recovering=False):
        if await is_held(self.store, queue.engagement_id, queue.session_id):
            # Items stay queued, unclaimed and unreviewed; release wakes them.
            return
        received = await _received_message_wakes(self.store, queue)
        if received:
            # A turn that was running read the message, so no turn is owed.
            items = [
                {
                    **item,
                    "status": "cancelled",
                    "detail": "Butler already received this message.",
                }
                if item["id"] in received
                else item
                for item in queue.items
            ]
            await self.store.update(
                ChatQueue,
                queue.id,
                {"items": retire_settled_items(items)},
                expected_revision=queue.revision,
            )
            return
        # Older releases classified deliberate stops as failures needing review,
        # and a review written while a turn was only parked (waiting_callback
        # across a restart) is stale once that turn finishes. Reconcile from the
        # durable turn without re-dispatching its request.
        settled = {}
        for item in queue.items:
            if item["status"] == "needs_review" and item.get("turn_id"):
                status = (await self.turn(queue.session_id, item["turn_id"])).status
                if status in {"cancelled", "complete"}:
                    settled[item["id"]] = status
        if settled:
            items = []
            for item in queue.items:
                if item["id"] not in settled:
                    items.append(item)
                elif settled[item["id"]] == "cancelled":
                    items.append(
                        {**item, "status": "cancelled", "detail": "Stopped by operator"}
                    )
                else:
                    completed = {**item, "status": "complete"}
                    completed.pop("detail", None)
                    items.append(completed)
            (
                await self.store.update(
                    ChatQueue,
                    queue.id,
                    {
                        "items": retire_settled_items(items),
                        "paused": queue.paused or "cancelled" in settled.values(),
                    },
                    expected_revision=queue.revision,
                )
            )
            return
        sending = next(
            (item for item in queue.items if item["status"] in {"claiming", "sending"}),
            None,
        )
        if sending:
            if sending["status"] == "claiming":
                if sending["id"] not in self._inflight and (
                    recovering or sending["id"] not in self._claimed
                ):
                    # A Core that is gone made this claim. A response is saved
                    # with its link in one transaction, which also ends the
                    # claim, so none exists and nothing was sent: it is queued
                    # again. A dispatcher still alive cannot link it twice.
                    await self._requeue_claim(queue.id, sending["id"])
                    return
                if sending["id"] not in self._inflight:
                    if sending[
                        "id"
                    ] in self._undispatched and await self._requeue_undispatched(
                        queue.id, sending["id"]
                    ):
                        return
                    (
                        await self.review(
                            queue,
                            sending["id"],
                            "Dispatch was interrupted before a response was linked. Review before retrying as a new message",
                            # Nothing was sent, whatever cut the claim off.
                            core_stopped=True,
                        )
                    )
                return
            self._undispatched.pop(sending["id"], None)
            self._claimed.discard(sending["id"])
            turn = await self.turn(queue.session_id, sending["turn_id"])
            resumes = await self._core_resumes(turn)
            queue = await self._explain_wait(queue, resumes)
            if resumes:
                return
            if turn.status in TERMINAL:
                # Read from the turn, not from ``recovering``: a queue held at
                # startup is first looked at when its hold is released.
                core_stopped = await self._stopped_by_core(turn)
                if (recovering or core_stopped) and await self._never_reached_vendor(
                    turn
                ):
                    # Core stopped between saving this follow-up's response
                    # and sending it: it is sent again, as a provider's is.
                    await self._requeue_unsent(queue, sending["id"], turn.id)
                elif turn.status not in {"complete", "cancelled"}:
                    (
                        await self.review(
                            queue,
                            sending["id"],
                            f"Response stopped or failed: {turn.error or turn.status}. Inspect its source turn before retrying as a new message",
                            failed_turn_id=turn.id,
                            # Core resumes an interrupted provider response
                            # itself; a harness response it never replays.
                            core_stopped=core_stopped,
                        )
                    )
                else:
                    items = [dict(item) for item in queue.items]
                    next(item for item in items if item["id"] == sending["id"])[
                        "status"
                    ] = turn.status
                    (
                        await self.store.update(
                            ChatQueue,
                            queue.id,
                            {
                                "items": retire_settled_items(items),
                                # A stop the operator made to send the next
                                # follow-up now, or a project hold's stop,
                                # does not hold the queue.
                                "paused": queue.paused
                                or (
                                    turn.status == "cancelled"
                                    and queue.resume_after_turn_id != turn.id
                                ),
                            },
                            expected_revision=queue.revision,
                        )
                    )
            elif turn.status in {"waiting_approval", "waiting_callback"}:
                # Pending input or a background result blocks dispatch; resolving
                # it allows this same turn to finish. A subagent wait is ended
                # for the next follow-up instead of holding it.
                if turn.status == "waiting_callback" and _ready_item(queue):
                    await self.chat.end_subagent_wait_for_follow_up(turn)
                return
            elif (
                turn.backend == ChatBackend.PROVIDER.value
                and self.chat.has_active_provider_turn(turn.id)
            ):
                # Startup already reclaimed this safe turn. Keep its linked
                # follow-up sending until the same turn reaches a durable end.
                return
            elif recovering:
                (
                    await self.review(
                        queue,
                        sending["id"],
                        "Core restarted with a response in progress. Delivery is uncertain; inspect the conversation",
                    )
                )
            return
        if queue.paused:
            return
        item = next((item for item in queue.items if item["status"] in EDITABLE), None)
        if not item or item["status"] == "needs_review":
            return
        latest = await self.latest_turn(queue.session_id)
        resumes = latest is not None and await self._core_resumes(latest)
        queue = await self._explain_wait(queue, resumes)
        if resumes:
            return
        if latest and latest.status not in TERMINAL:
            if latest.status == "waiting_callback" and item["status"] == "queued":
                # A subagent wait can last as long as its subagents run; end
                # it so this follow-up is the next turn. Approvals and command
                # callbacks keep blocking.
                await self.chat.end_subagent_wait_for_follow_up(latest)
            return
        if (
            latest
            and latest.status != "complete"
            and queue.resume_after_turn_id != latest.id
            # A monitor check reads the thread afresh; an earlier stopped or
            # failed response does not need the operator's review first.
            and not str(item.get("key") or "").startswith(MONITOR_WAKE_KEY_PREFIX)
        ):
            (
                await self.review(
                    queue,
                    item["id"],
                    "Previous response stopped or failed. Review the next message before resuming",
                )
            )
            return
        self._inflight.add(item["id"])
        self._claimed.add(item["id"])
        try:
            if item.get(FOLLOWS_CHAT_SETTINGS):
                await self._apply_waiting_settings(queue.session_id)
                item = await self._with_chat_settings(item)
            request = await self.authorization_valid(item)
            request._operator_message = True
            if request.backend == ChatBackend.PROVIDER:
                # Model and effort are conversation settings the operator can
                # change while earlier work runs; the follow-up is the next turn,
                # so it uses the current ones. Another provider is a different
                # authorization, which the operator reviews instead.
                session = await self.store.get(ChatSession, queue.session_id)
                if session.provider_profile_id != request.provider_id:
                    (
                        await self.review(
                            queue,
                            item["id"],
                            "The conversation moved to another provider after this message was queued. Review it before sending",
                        )
                    )
                    return
                request = request.model_copy(
                    update={
                        "model": session.model,
                        "reasoning_effort": session.metadata.get(
                            "reasoning_effort", request.reasoning_effort
                        ),
                    }
                )
            items = [dict(row) for row in queue.items]
            row = next(row for row in items if row["id"] == item["id"])
            row.update(item, status="claiming")
            claimed = await self.store.update(
                ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
            )
            claim = (claimed.id, claimed.revision, item["id"])
            if (
                item.get(FOLLOWS_CHAT_SETTINGS)
                and await self._with_chat_settings(item) != item
            ):
                # The settings changed just before the claim, which now holds
                # any further switch: send it on the next pass, with the new ones.
                await self._requeue_claim(queue.id, item["id"])
                return
            if request.backend == ChatBackend.PROVIDER:
                request.stream = True
                request._queue_claim = claim
                prepared = await self.chat.prepare_async(request)
                await self.chat.start_provider_turn(prepared)
            else:
                context = (
                    "\n\nNebula-selected context:\n"
                    + json.dumps(
                        [
                            entry.model_dump(mode="json")
                            for entry in request.context_attachments
                        ],
                        ensure_ascii=False,
                    )
                    if request.context_attachments
                    else ""
                )
                await self._bind_browser(request)
                _, _, turn = await self.harness.prepare_chat(
                    engagement_id=request.engagement_id,
                    profile_id=request.harness_profile_id,
                    model=request.model,
                    prompt=request.messages[-1].content,
                    chat_session_id=request.session_id,
                    harness_session_id=None,
                    mcp_server_ids=request.mcp_server_ids,
                    runtime_context=context,
                    context_attachments=[
                        entry.model_dump(mode="json")
                        for entry in request.context_attachments
                    ],
                    allow_remote_mcp=request.allow_cloud_tool_results,
                    include_knowledge=request.include_knowledge,
                    allow_cloud_knowledge=request.allow_cloud_knowledge,
                    max_artifact_queries=request.max_artifact_queries,
                    harness_mode=request.harness_mode,
                    planning_enabled=request.planning_enabled,
                    harness_skill=HarnessSkillInvocation.model_validate(
                        request.harness_skill
                    )
                    if request.harness_skill
                    else None,
                    harness_reasoning_effort=request.harness_reasoning_effort,
                    harness_service_tier=request.harness_service_tier,
                    harness_cyber_access_program=request.harness_cyber_access_program,
                    max_tool_calls=request.max_tool_calls,
                    # What the message leaves unset stays as the chat saved it.
                    hook_ids=request.hook_ids
                    if request.hook_ids or item.get("hooks_chosen")
                    else None,
                    skill_selections=request.skill_selections
                    + ([request.skill] if request.skill else [])
                    or None,
                    allowed_tool_names=request.allowed_tool_names,
                    allow_mcp_catalog=request.allow_mcp_catalog,
                    ssh_environment_ids=request.ssh_environment_ids,
                    provider_subagent=request.harness_provider_subagent(),
                    pending_provider_subagent=request.harness_pending_provider_subagent(),
                    allow_agent_messaging=request.allow_agent_messaging,
                    control_assistant=request.control_assistant,
                    client_surface=request.client_surface,
                    queue_claim=claim,
                )
                await self.harness.start_chat_turn(turn.id)
        except (
            ConflictError
        ):  # diagnostic-expected: concurrent mutation wins and dispatch is paused
            # A concurrent edit/pause or turn reservation wins. Do not run a stale request.
            current = await self.store.get(ChatQueue, queue.id)
            if any(
                row["id"] == item["id"] and row["status"] == "claiming"
                for row in current.items
            ):
                (
                    await self.review(
                        current,
                        item["id"],
                        "Queue or runtime changed during dispatch. Reload and review this message",
                    )
                )
            elif current.revision == queue.revision:
                (
                    await self.review(
                        current,
                        item["id"],
                        "Runtime authorization changed. Edit the follow-up to review its configuration",
                    )
                )
        except ChatHistoryConflict as exc:  # diagnostic-expected: a direct Send that won the race is busy, not a failure
            # The conversation grew a response this drainer did not start: an
            # operator's direct Send won the race. That is not a failure of the
            # follow-up, so leave it queued and let a later poll dispatch it once
            # the response settles instead of parking the queue for review.
            if await self._session_busy(queue.session_id, latest):
                (await self._requeue_claim(queue.id, item["id"]))
            else:
                (await self._review_failed_dispatch(queue.id, item["id"], exc))
        except Exception as exc:  # diagnostic-expected: recorded and parked for review by _review_failed_dispatch
            (await self._review_failed_dispatch(queue.id, item["id"], exc))
        finally:
            self._inflight.discard(item["id"])

    async def queues(self, *, skip_dormant=False):
        """Every queue, or with ``skip_dormant`` only those ``step`` could act on.

        Row versions are read without payloads; a queue last seen dormant at
        its current revision is not parsed again until a write changes it.
        """
        database = self.store.database
        candidates = select(EntityRow).where(
            EntityRow.kind == literal(ChatQueue.entity_kind, literal_execute=True)
        )
        with database.read_only():
            async with database.session() as session:
                # Startup still validates every saved queue. Recurring PostgreSQL
                # passes can seek straight to queues that could need reconciliation.
                if not skip_dormant:
                    return readable_entities(
                        await session.scalars(candidates), ChatQueue
                    )
                versions_query = candidates.with_only_columns(
                    EntityRow.id, EntityRow.revision
                )
                if database.engine.dialect.name == "postgresql":
                    versions_query = versions_query.where(
                        func.nebula_chat_queue_has_work(EntityRow.payload)
                    )
                versions = dict((await session.execute(versions_query)).all())
                self._dormant = {
                    key: revision
                    for key, revision in self._dormant.items()
                    if key in versions
                }
                self._parked = {
                    key: seen for key, seen in self._parked.items() if key in versions
                }
                wanted = [
                    key
                    for key, revision in versions.items()
                    if self._dormant.get(key) != revision
                    and self._parked.get(key, (None,))[0] != revision
                ]
                if not wanted:
                    return []
                # Keep corrupt payloads isolated; a bad queue cannot stop others.
                return readable_entities(
                    await session.scalars(candidates.where(EntityRow.id.in_(wanted))),
                    ChatQueue,
                )

    def _remember_dormancy(self, queue):
        """True, and remembered, when only a write to the queue gives it work."""
        self._parked.pop(queue.id, None)
        if queue_is_dormant(queue):
            self._dormant[queue.id] = queue.revision
            return True
        self._dormant.pop(queue.id, None)
        return False

    async def _waits_on_turn(self, queue):
        """True while ``queue`` waits on a response that is still running.

        A queue that waits only for a turn of its conversation to change
        status is parked instead: chat activity in that conversation, a write
        to the queue or a safety pass reads it again.
        """
        if self._remember_dormancy(queue):
            return False
        if any(item["status"] == "claiming" for item in queue.items):
            return True
        sending = next(
            (item for item in queue.items if item["status"] == "sending"), None
        )
        if sending is not None:
            if not sending.get("turn_id"):
                return True
            turn = await self.turn(queue.session_id, sending["turn_id"])
            if turn.status not in RESTING_TURNS:
                return True
        elif not queue_is_dormant(queue, reviews_resting=True):
            # The next follow-up is ready; step dispatches it once the latest
            # turn ends. One waiting for an approval or callback can take hours.
            if queue.session_id in self._latest_seen:
                latest = self._latest_seen[queue.session_id]
            else:
                latest = await self.latest_turn(queue.session_id)
            if latest is None or latest.status not in RESTING_TURNS:
                return True
        self._parked[queue.id] = (queue.revision, queue.session_id)
        return False

    async def startup(self):
        self._stopping = False
        for queue in await self.queues():
            try:
                await self.step(queue, recovering=True)
            except (
                ConflictError,
                NotFoundError,
            ):  # diagnostic-expected: concurrent queue changes will be reread by the worker
                continue
            except Exception as exc:
                # The worker retries this queue; the others still recover.
                record_caught_exception(
                    "chat",
                    "chat.queue.restart_recovery_failed",
                    "A conversation's follow-ups could not be recovered at startup; the worker retries.",
                    exc,
                    stage="queue",
                )
        self.task = create_diagnostic_task(
            self.run(),
            feature="chat",
            event_code="chat.queue.worker_failed",
            failure_message="Core follow-up dispatch stopped unexpectedly",
            name="nebula-chat-follow-ups",
        )

    async def reconcile(self):
        """Step every queue that can act; return conversations waiting on a turn."""
        watched = set()
        for queue in await self.queues(skip_dormant=True):
            if self._stopping:
                break
            try:
                self._latest_seen.pop(queue.session_id, None)
                await self.step(queue)
                if await self._waits_on_turn(queue):
                    watched.add(queue.session_id)
            except (
                ConflictError,
                NotFoundError,
            ):  # diagnostic-expected: reload concurrent queue changes on the next poll
                # Concurrent edits/deletion are re-read on the next iteration.
                watched.add(queue.session_id)
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.queue.poll_failed",
                    "Follow-up reconciliation failed",
                    exc,
                    stage="queue",
                )
                watched.add(queue.session_id)
        self._latest_seen.clear()
        return watched

    async def run(self):
        loop = asyncio.get_running_loop()
        safety_at = loop.time() + SAFETY_POLL_SECONDS
        failures = 0
        while not self._stopping:
            if loop.time() >= safety_at:
                self._parked.clear()
                safety_at = loop.time() + SAFETY_POLL_SECONDS
            # Clear before reading so a write during this pass wakes the next.
            self._wake.clear()
            self._pass_activity = set()
            try:
                self._watched = await self.reconcile()
                failures = 0
            except Exception as exc:
                # An unavailable database must not end dispatch for good.
                failures += 1
                if failures == 1:
                    record_caught_exception(
                        "chat",
                        "chat.queue.read_failed",
                        "Follow-up queues could not be read; dispatch keeps retrying.",
                        exc,
                        stage="queue",
                    )
                await asyncio.sleep(
                    min(
                        FAILURE_RETRY_MAX_SECONDS,
                        ACTIVE_POLL_SECONDS * 2 ** min(failures, 10),
                    )
                )
                continue
            finally:
                activity, self._pass_activity = self._pass_activity, None
            if self._stopping:
                return
            # A turn that changed while this pass read it is read again.
            if self._reopen(activity) or activity & self._watched:
                self._wake.set()
            deadline = (
                min(safety_at, loop.time() + ACTIVE_POLL_SECONDS)
                if self._watched
                else safety_at
            )
            try:
                # asyncio.timeout never swallows the cancellation that stops
                # this task, unlike wait_for on Python 3.11.
                async with asyncio.timeout_at(deadline):
                    await self._wake.wait()
            except TimeoutError:
                # diagnostic-expected: the poll interval elapsed without a wake; the next pass rereads queue versions.
                continue
            await asyncio.sleep(WAKE_COALESCE_SECONDS)

    async def shutdown(self):
        self._stopping = True
        # Wake a waiting loop so it sees the flag even if a cancel is lost.
        self._wake.set()
        if self.task:
            await cancel_and_join(self.task)


def queue_router(service):
    router = APIRouter(tags=["chat"])

    @router.get("/chat/sessions/{session_id}/queue")
    async def get_queue(session_id: str, request: Request, response: Response):
        queue = await service.get(session_id)
        value = queue.model_dump(mode="json")
        present = await service.exists(session_id)
        if not present:
            value["revision"] = 0
        # Open conversations poll this; an unchanged queue answers 304. A queue
        # not created yet is synthesized with fresh timestamps on every read,
        # so its validator names the absence instead of that content.
        etag = (
            content_etag("queue", value)
            if present
            else revision_etag("queue", "absent")
        )
        unchanged = conditional(request, response, etag)
        return unchanged or value

    @router.post("/chat/sessions/{session_id}/queue")
    async def write_queue(session_id: str, body: QueueWrite, request: Request):
        queue = await service.write(
            session_id, body, getattr(request.state, "auth_device_id", None)
        )
        if body.action == "enqueue":
            (await unarchive_chat_session(service.store, session_id))
        return queue

    return router
