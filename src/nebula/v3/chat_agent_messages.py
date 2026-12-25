"""Durable, project-scoped messaging between independent main chat agents.

Peer messaging is separate from parent/child subagent messaging. A main agent
can discover only non-subagent conversations in its own project, send a bounded
message, and read messages addressed to it. Core writes each incoming message
to the recipient transcript for operator visibility and next-turn delivery.
When the recipient is already working, Core injects the unread inbox before the
provider's next routing step or steers a supported harness turn.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Collection, Iterable
from uuid import NAMESPACE_URL, uuid5

from .chat_subagents import (
    CORE_DELIVERY_RESULTS,
    FOLLOW_UP_WAITING_NOTE,
    HARNESS_REPORT_CONTEXT_CHARACTERS,
    CoreDelivery,
    DeliveryItem,
    follow_up_queued,
    harness_result_fits,
    pack_delivery,
    provider_result_fits,
)
from .domain import (
    ChatAgentMessage,
    ChatAgentMessageStatus,
    ChatBackend,
    ChatGoal,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    RiskClass,
    ScopePolicy,
    utc_now,
)
from .diagnostics import record_caught_exception
from .goal_coordination import group_for_session
from .runtime_platform import RuntimeToolComponents, require_project_scope
from .storage import ChatSessionAgentRow, ConflictError, NotFoundError
from .tools import (
    InvalidToolArguments,
    ToolExecutionResult,
    ToolInvocation,
    ToolNotPermitted,
    ToolSpec,
    refused_before_execution,
)

if TYPE_CHECKING:
    from .storage import NebulaStore, StoreTransaction


AGENT_MESSAGE_TOOL_NAMES = frozenset(
    {"list_agents", "send_agent_message", "read_agent_messages"}
)

AGENT_MESSAGE_ROUTING_INSTRUCTIONS = """

Peer agents: list_agents discovers other independent main conversations in this
project. send_agent_message shares a concise finding, request, or coordination
decision with one of them. read_agent_messages returns messages they sent you;
Core also delivers unread messages before your next tool step. Agents cannot
message subagents, archived conversations, temporary assistants, themselves, or
conversations in another project. If you have a coordination group, check its
goal objectives and statuses before overlapping work. Message peers about
decisions, blockers, or handoffs that affect them. Do not send routine progress.
A message
starts an idle Butler conversation; any other idle agent receives it on its next turn."""

# The contract a paused turn resumes against; see SUBAGENT_TOOLS_CONTRACT.
AGENT_MESSAGE_TOOLS_CONTRACT = "agent-messages-v1"
# Before contract versions the digest hashed every ToolSpec field.
_LEGACY_AGENT_MESSAGE_DIGEST = re.compile(r"agent-messages-[0-9a-f]{16}")
_INBOX_NOTE = (
    "Messages from independent peer agents in this project. Act on "
    "their content when relevant; reply with send_agent_message."
)

# A read waits this long for a message unless the caller chooses otherwise.
READ_WAIT_DEFAULT_SECONDS = 60


@dataclass
class _InboxWait:
    """One harness ``agent.read`` waiting for its turn's next input."""

    turn_id: str | None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted: bool = False


_UNFINISHED = {
    ChatTurnStatus.QUEUED,
    ChatTurnStatus.ROUTING,
    ChatTurnStatus.WAITING_APPROVAL,
    ChatTurnStatus.WAITING_CALLBACK,
    ChatTurnStatus.FINALIZING,
}


async def resolve_agent_messaging_choice(
    store: NebulaStore,
    engagement_id: str,
    session: ChatSession | None,
    requested: bool | None,
    *,
    control_assistant: bool = False,
) -> bool:
    """Use the project default once; an existing conversation owns its choice."""

    if session is not None and not AgentMessageService._eligible(session):
        return False
    if requested is not None:
        return requested
    if session is not None:
        return session.metadata.get("allow_agent_messaging") is True
    with store.database.read_only():
        project = await store.get(Engagement, engagement_id)
    return project.assistant_defaults.allow_agent_messaging


class AgentMessageService:
    """Own peer discovery, durable delivery, and active-turn notification."""

    def __init__(self, store: NebulaStore) -> None:
        self.store = store
        self.harness_steer: Callable[[str, str], Awaitable[bool]] | None = None
        # Queues a turn in a Butler conversation that carries a message.
        self.butler_wake: (
            Callable[[ChatSession, ChatAgentMessage], Awaitable[bool]] | None
        ) = None
        self._inbox_waits: dict[str, list[_InboxWait]] = {}
        # The turn, by conversation, that got other input while no read of it
        # was waiting. A later turn has nothing of it left to read.
        self._unread_input: dict[str, str] = {}

    @staticmethod
    def _eligible(session: ChatSession | ChatSessionAgentRow) -> bool:
        return not (
            isinstance(session.metadata.get("subagent_id"), str)
            or session.metadata.get("temporary_assistant") is True
            or session.metadata.get("side_chat") is True
            or isinstance(session.metadata.get("archived_at"), str)
        )

    @classmethod
    def _addressable(cls, session: ChatSession | ChatSessionAgentRow) -> bool:
        return (
            cls._eligible(session)
            and session.metadata.get("allow_agent_messaging") is True
        )

    @classmethod
    def _can_message(
        cls,
        sender: ChatSession,
        recipient: ChatSession | ChatSessionAgentRow,
        project: Engagement,
    ) -> bool:
        if (
            sender.id == recipient.id
            or not cls._eligible(sender)
            or not cls._eligible(recipient)
        ):
            return False
        if cls._addressable(sender) and cls._addressable(recipient):
            return True
        group = group_for_session(project, sender.id)
        return group is not None and recipient.id in group.session_ids

    async def _invoking_session(self, invocation: ToolInvocation) -> ChatSession:
        if not invocation.chat_session_id:
            raise ToolNotPermitted(
                "agent messaging requires a chat session",
                rule="agent_messages.chat_session",
            )
        session = await self.store.get(ChatSession, invocation.chat_session_id)
        if not self._eligible(session) or not (
            self._addressable(session)
            or group_for_session(
                await self.store.get(Engagement, session.engagement_id), session.id
            )
        ):
            raise ToolNotPermitted(
                "agent messaging is turned off for this conversation",
                rule="agent_messages.turned_off",
            )
        if session.engagement_id != invocation.engagement_id:
            raise ToolNotPermitted(
                "agent messaging is limited to this project",
                rule="agent_messages.project",
            )
        return session

    async def peers(self, session: ChatSession) -> list[dict[str, Any]]:
        project = await self.store.get(Engagement, session.engagement_id)
        turns = await self.store.chat_turn_status_rows(
            list(_UNFINISHED),
            engagement_id=session.engagement_id,
        )
        active = {turn.session_id: turn.status.value for turn in turns}
        peers: list[dict[str, Any]] = []
        for candidate in await self.store.chat_session_agent_rows(
            engagement_id=session.engagement_id,
        ):
            if not self._can_message(session, candidate, project):
                continue
            peers.append(
                {
                    "session_id": candidate.id,
                    "title": candidate.title,
                    "backend": candidate.backend,
                    "model": candidate.model,
                    "state": active.get(candidate.id, "idle"),
                }
            )
        return sorted(
            peers, key=lambda item: (item["title"].casefold(), item["session_id"])
        )

    async def pending(self, recipient_session_id: str) -> list[ChatAgentMessage]:
        with self.store.database.read_only():
            messages = await self.store.find_entities(
                ChatAgentMessage,
                {
                    "recipient_session_id": recipient_session_id,
                    "status": ChatAgentMessageStatus.PENDING.value,
                },
            )
        return sorted(messages, key=lambda item: (item.created_at, item.id))

    async def _mark_delivered(self, messages: Iterable[ChatAgentMessage]) -> None:
        for message in messages:
            for _ in range(3):
                latest = await self.store.get(ChatAgentMessage, message.id)
                if latest.status != ChatAgentMessageStatus.PENDING:
                    break
                try:
                    (
                        await self.store.update(
                            ChatAgentMessage,
                            latest.id,
                            {
                                "status": ChatAgentMessageStatus.DELIVERED,
                                "delivered_at": utc_now(),
                            },
                            expected_revision=latest.revision,
                        )
                    )
                    break
                except ConflictError:  # diagnostic-expected: optimistic delivery retry
                    continue

    async def _views(
        self, messages: Iterable[ChatAgentMessage]
    ) -> list[dict[str, Any]]:
        views: list[dict[str, Any]] = []
        for message in messages:
            try:
                sender = await self.store.get(ChatSession, message.sender_session_id)
                sender_title = sender.title
            except (
                NotFoundError
            ):  # diagnostic-expected: sender conversation was deleted
                sender_title = "Deleted conversation"
            views.append(
                {
                    "message_id": message.id,
                    "sender_session_id": message.sender_session_id,
                    "sender_title": sender_title,
                    "content": message.content,
                    "sent_at": message.created_at.isoformat(),
                }
            )
        return views

    async def _items(self, recipient_session_id: str) -> list[DeliveryItem]:
        messages = await self.pending(recipient_session_id)
        items: list[DeliveryItem] = []
        for message, view in zip(messages, (await self._views(messages))):

            def make(
                text: str,
                part: str | None,
                last: bool,
                base: dict[str, Any] = view,
            ) -> dict[str, Any]:
                del last
                return {**base, "content": text, **({"part": part} if part else {})}

            # One key: messages arrive in the order they were sent.
            items.append(
                DeliveryItem(
                    key="inbox", text=message.content, make=make, source=message
                )
            )
        return items

    @staticmethod
    def _render(
        views: list[dict[str, Any]], more: bool, *, harness: bool = False
    ) -> dict[str, Any]:
        output: dict[str, Any] = {
            "messages": views,
            "note": _INBOX_NOTE
            if views or more
            else "No new messages from peer agents.",
        }
        if any("part" in view for view in views):
            output["note"] += (
                " A message too long for one result arrives in numbered parts."
            )
        if more:
            output["more_messages"] = "More messages did not fit in this result; " + (
                "call agent.read to receive them."
                if harness
                else "Core delivers them before your next step."
            )
        return output

    async def inbox(
        self,
        recipient_session_id: str,
        *,
        mark: bool = True,
        harness: bool = False,
        text: bool = False,
    ) -> dict[str, Any]:
        """Unread peer messages as one result that fits its bound.

        A provider tool result fits the model-delivery bound, a harness tool
        result its MCP output, and with ``text`` a harness prompt; a harness
        always gets at least the oldest message. Only what the result carries
        is marked, and a snapshot for a prompt (``mark`` off) is marked once
        the vendor accepted it.
        """

        recipient = await self.store.get(ChatSession, recipient_session_id)
        items = await self._items(recipient.id)

        def render(views: list[dict[str, Any]], more: bool) -> dict[str, Any]:
            return self._render(views, more, harness=harness)

        def fits(output: dict[str, Any]) -> bool:
            if text:
                return (
                    len(json.dumps(output["messages"], ensure_ascii=False))
                    <= HARNESS_REPORT_CONTEXT_CHARACTERS
                )
            return (harness_result_fits if harness else provider_result_fits)(output)

        results, left = pack_delivery(items, render, fits, force_first=harness)
        delivered = results[0].delivered if results else []
        if mark and delivered:
            (await self._mark_delivered(item.source for item in delivered))
        return render(results[0].views if results else [], bool(left))

    async def unread_in_history(
        self, session_id: str, loaded_message_ids: Collection[str]
    ) -> list[ChatAgentMessage]:
        """Unread messages a provider turn carries in its loaded transcript."""

        return [
            message
            for message in (await self.pending(session_id))
            if message.transcript_message_id in loaded_message_ids
        ]

    @staticmethod
    async def stage_delivered(
        transaction: StoreTransaction, messages: Iterable[ChatAgentMessage]
    ) -> None:
        """Mark messages received in the commit that saves what carries them.

        A message another writer changed since it was read raises
        ``ConflictError``, so the caller reads the unread messages again.
        """

        for message in messages:
            await transaction.update(
                ChatAgentMessage,
                message.id,
                {
                    "status": ChatAgentMessageStatus.DELIVERED,
                    "delivered_at": utc_now(),
                },
                expected_revision=message.revision,
            )

    async def mark_message_ids_delivered(self, message_ids: Collection[str]) -> None:
        """Mark the exact inbox snapshot inserted into a harness turn."""

        messages: list[ChatAgentMessage] = []
        for message_id in dict.fromkeys(message_ids):
            try:
                messages.append((await self.store.get(ChatAgentMessage, message_id)))
            except NotFoundError:  # diagnostic-expected: stale inbox reference
                continue
        if messages:
            (await self._mark_delivered(messages))

    async def routing_delivery(
        self, turn: ChatTurn, tool_names: Collection[str]
    ) -> CoreDelivery | None:
        """Unread peer messages for a working provider turn, as the results
        of steps Core adds before its next routing call; a message too long
        for one result arrives in numbered parts."""

        if "read_agent_messages" not in tool_names:
            return None
        items = await self._items(turn.session_id)
        if not items:
            return None
        results, left = pack_delivery(
            items,
            self._render,
            provider_result_fits,
            parts=True,
            max_results=CORE_DELIVERY_RESULTS,
        )
        steps: list[tuple[dict[str, Any], str]] = []
        for index, result in enumerate(results, 1):
            part = next((view["part"] for view in result.views if "part" in view), None)
            count = len(result.delivered)
            steps.append(
                (
                    self._render(result.views, bool(left) and index == len(results)),
                    f"Part {part} of a message from a peer agent"
                    if part
                    else f"{count} message{'' if count == 1 else 's'} from peer agents",
                )
            )
        delivered = [item.source for result in results for item in result.delivered]
        if not steps:
            return None
        return CoreDelivery(
            "read_agent_messages", steps, lambda: self._mark_delivered(delivered)
        )

    async def list_output(self, invocation: ToolInvocation) -> dict[str, Any]:
        session = await self._invoking_session(invocation)
        peers = await self.peers(session)
        project = await self.store.get(Engagement, session.engagement_id)
        group = group_for_session(project, session.id)
        result = {
            "agents": peers,
            "unread": (await self._views((await self.pending(session.id)))),
            "note": "Use a session_id from this list with send_agent_message.",
        }
        if group is not None:
            members = {peer["session_id"]: peer["title"] for peer in peers}
            members[session.id] = session.title
            goals = await self.store.find_entities(
                ChatGoal,
                {"session_id": group.session_ids},
                engagement_id=session.engagement_id,
            )
            result["coordination_group"] = [
                {
                    "session_id": goal.session_id,
                    "title": members[goal.session_id],
                    "objective": goal.objective[:1000],
                    "status": goal.status.value,
                }
                for goal in goals
                if goal.session_id in members
            ]
        return result

    async def read_output(self, invocation: ToolInvocation) -> dict[str, Any]:
        return await self.inbox(
            (await self._invoking_session(invocation)).id,
            harness=invocation.runtime_session_kind == "harness",
        )

    async def wait_output(
        self,
        invocation: ToolInvocation,
        timeout_seconds: float,
        *,
        still_waiting: Callable[[], bool],
    ) -> dict[str, Any]:
        """Unread messages, waiting inside a harness call until one arrives.

        Anything else added to the turn (operator guidance, a supervisor note,
        a subagent report) and a queued follow-up end the wait too: the vendor
        reads added input only once this call returns.
        """

        session_id = (await self._invoking_session(invocation)).id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        # Input the vendor took just before this call is read only after it.
        turn_id = invocation.chat_turn_id
        unread_turn_id = self._unread_input.pop(session_id, None)
        wait = _InboxWait(
            turn_id, interrupted=turn_id is not None and unread_turn_id == turn_id
        )
        self._inbox_waits.setdefault(session_id, []).append(wait)
        follow_up = False
        try:
            while still_waiting():
                wait.changed.clear()
                if wait.interrupted or await self.pending(session_id):
                    break
                if await follow_up_queued(self.store, session_id):
                    follow_up = True
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    # The short poll covers a message saved by another worker.
                    await asyncio.wait_for(
                        wait.changed.wait(), timeout=min(remaining, 2.0)
                    )
                except (
                    asyncio.TimeoutError
                ):  # diagnostic-expected: poll interval elapsed; re-check the inbox
                    pass
        finally:
            waits = self._inbox_waits[session_id]
            waits.remove(wait)
            if not waits:
                del self._inbox_waits[session_id]
        # Read after leaving the wait list: a send that saw this wait left its
        # message here instead of steering it into the turn. When the turn has
        # ended nobody reads this result, so its messages stay unread.
        output = await self.inbox(session_id, harness=True, mark=still_waiting())
        if follow_up:
            output["follow_up_waiting"] = FOLLOW_UP_WAITING_NOTE
        elif wait.interrupted and not output["messages"]:
            output["note"] = (
                "The wait ended because new input was added to this turn; "
                "act on it before you wait again."
            )
        elif not output["messages"]:
            output["note"] += (
                " To keep waiting for a reply, call agent.read with a longer "
                "wait_seconds; it returns as soon as a message or other input "
                "arrives."
            )
        return output

    def input_added(self, session_id: str, turn_id: str) -> None:
        """End a turn's inbox waits: it received other input."""

        waits = [
            wait
            for wait in self._inbox_waits.get(session_id, [])
            if wait.turn_id == turn_id
        ]
        if not waits:
            self._unread_input[session_id] = turn_id
        for wait in waits:
            wait.interrupted = True
            wait.changed.set()

    async def _wake_butler(
        self, sender: ChatSession, recipient: ChatSession, message: ChatAgentMessage
    ) -> tuple[str, str] | None:
        """Queue a Butler turn on a goal or chat's message.

        Returns the delivery and note for the sender, or None when nothing was
        queued. Only Butler is started: other idle chats stay as the operator
        left them. One Butler conversation never starts another.

        A working Butler gets the queued turn too: its turn may be past its
        last inbox read, and only the turn itself could tell. The queue drops
        the turn when the running one receives the message.
        """

        if (
            self.butler_wake is None
            or recipient.metadata.get("control_assistant") is not True
            or sender.metadata.get("control_assistant") is True
        ):
            return None
        try:
            busy = any(
                turn.session_id == recipient.id
                for turn in await self.store.chat_turn_status_rows(
                    list(_UNFINISHED), engagement_id=recipient.engagement_id
                )
            )
            if not await self.butler_wake(sender, message):
                return None
            from .chat_queue import follow_up_blocker

            blocker = await follow_up_blocker(self.store, recipient)
            if blocker is not None:
                return (
                    "queued",
                    f"Saved for Butler, but no turn starts on it yet. {blocker}.",
                )
            if busy:
                return (
                    "queued",
                    "Butler is working. Its running turn reads this before its next "
                    "step, or Butler starts a turn on it when that turn ends; its "
                    "reply reaches you during your turn or at the start of your "
                    "next one.",
                )
            return (
                "woken",
                "Butler starts a turn on this message; its reply reaches you "
                "during your turn or at the start of your next one.",
            )
        except Exception as exc:
            # The message is saved either way, so the send itself succeeded.
            record_caught_exception(
                "chat",
                "chat.agent_message.butler_wake_failed",
                "A peer message could not start its Butler conversation; it "
                "stays unread for Butler's next turn.",
                exc,
                stage="agent-message",
            )
            return None

    async def _existing(
        self, sender_session_id: str, idempotency_key: str | None
    ) -> ChatAgentMessage | None:
        if not idempotency_key:
            return None
        matches = await self.store.find_entities(
            ChatAgentMessage,
            {
                "sender_session_id": sender_session_id,
                "idempotency_key": idempotency_key,
            },
        )
        return matches[0] if matches else None

    async def send(
        self,
        invocation: ToolInvocation,
        recipient_session_id: str,
        content: str,
    ) -> dict[str, Any]:
        sender = await self._invoking_session(invocation)
        content = content.strip()
        # Refused before anything is stored, so these had no effect.
        if not content:
            raise refused_before_execution(
                InvalidToolArguments("message must say something")
            )
        if len(content) > 20_000:
            raise refused_before_execution(
                InvalidToolArguments("message must be at most 20000 characters")
            )
        try:
            recipient = await self.store.get(ChatSession, recipient_session_id)
        except NotFoundError as exc:
            raise refused_before_execution(
                InvalidToolArguments("unknown peer agent session_id")
            ) from exc
        if (
            recipient.engagement_id != sender.engagement_id
            or recipient.id == sender.id
            or not self._can_message(
                sender,
                recipient,
                await self.store.get(Engagement, sender.engagement_id),
            )
        ):
            raise refused_before_execution(
                InvalidToolArguments("unknown peer agent session_id")
            )

        key = (
            invocation.idempotency_key
            or hashlib.sha256(
                json.dumps(
                    [sender.id, recipient.id, content],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        )
        existing = await self._existing(sender.id, key)
        if existing is not None:
            return self._send_view(existing)
        message_id = str(
            uuid5(NAMESPACE_URL, f"nebula:agent-message:{sender.id}:{key}")
        )
        transcript_id = str(
            uuid5(NAMESPACE_URL, f"nebula:agent-message-transcript:{message_id}")
        )
        message = ChatAgentMessage(
            id=message_id,
            engagement_id=sender.engagement_id,
            sender_session_id=sender.id,
            recipient_session_id=recipient.id,
            content=content,
            transcript_message_id=transcript_id,
            idempotency_key=key,
        )
        for attempt in range(3):
            current = await self.store.get(ChatSession, recipient.id)
            if (
                current.engagement_id != sender.engagement_id
                or current.id == sender.id
                or not self._eligible(current)
            ):
                # Recheck after the initial lookup so an archive/disable racing
                # this send wins through the session revision below.
                raise refused_before_execution(
                    InvalidToolArguments("unknown peer agent session_id")
                )
            stored = await self.store.list_session_entities(ChatMessage, recipient.id)
            recorded = current.metadata.get("last_sequence")
            sequence = (
                max(
                    [item.sequence for item in stored]
                    + [recorded if isinstance(recorded, int) else 0]
                )
                + 1
            )
            transcript = ChatMessage(
                id=transcript_id,
                engagement_id=sender.engagement_id,
                session_id=recipient.id,
                sequence=sequence,
                role=ChatRole.SYSTEM,
                content=content,
                metadata={
                    "kind": "agent_message",
                    "agent_message_id": message.id,
                    "sender_session_id": sender.id,
                    "sender_title": sender.title,
                },
            )
            try:
                async with self.store.transaction(immediate=True) as transaction:
                    project = await transaction.lock_project(sender.engagement_id)
                    latest_sender = await self.store.get(ChatSession, sender.id)
                    if not self._can_message(latest_sender, current, project):
                        raise refused_before_execution(
                            InvalidToolArguments("unknown peer agent session_id")
                        )
                    (
                        await transaction.update(
                            ChatSession,
                            current.id,
                            {
                                "metadata": {
                                    **current.metadata,
                                    "message_count": sequence,
                                    "last_sequence": sequence,
                                }
                            },
                            expected_revision=current.revision,
                        )
                    )
                    (await transaction.add(message))
                    (await transaction.add(transcript))
                break
            except ConflictError:
                existing = await self._existing(sender.id, key)
                if existing is not None:
                    return self._send_view(existing)
                if attempt == 2:
                    raise
        waits = self._inbox_waits.get(recipient.id, [])
        for wait in waits:
            wait.changed.set()
        steered = False
        if waits:
            # Its agent.read is waiting for exactly this and returns it.
            return {
                **self._send_view(message),
                "delivery": "read",
                "note": "The recipient was waiting for messages and receives it now.",
            }
        if recipient.backend == ChatBackend.HARNESS and self.harness_steer is not None:
            steered = await self.harness_steer(
                recipient.id,
                f'Peer agent message from "{sender.title}" ({sender.id}):\n\n{content}',
            )
            if steered:
                (await self._mark_delivered([message]))
        wake = None if steered else await self._wake_butler(sender, recipient, message)
        delivery, note = wake or (
            ("steered", "Delivered to its active turn.")
            if steered
            else (
                "queued",
                "Saved in its conversation. An active provider agent reads it "
                "before its next step; an idle agent reads it on its next turn.",
            )
        )
        return {
            **self._send_view((await self.store.get(ChatAgentMessage, message.id))),
            "delivery": delivery,
            "note": note,
        }

    def _send_view(self, message: ChatAgentMessage) -> dict[str, Any]:
        return {
            "message_id": message.id,
            "recipient_session_id": message.recipient_session_id,
            "status": message.status.value,
        }


class AgentMessageBroker:
    def __init__(self, service: AgentMessageService) -> None:
        self.service = service

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: Any | None = None,
    ) -> ToolExecutionResult:
        del scope, approval
        if invocation.tool_name == "list_agents":
            return ToolExecutionResult(
                output=(await self.service.list_output(invocation))
            )
        if invocation.tool_name == "read_agent_messages":
            return ToolExecutionResult(
                output=(await self.service.read_output(invocation))
            )
        if invocation.tool_name == "send_agent_message":
            return ToolExecutionResult(
                output=await self.service.send(
                    invocation,
                    str(invocation.arguments.get("session_id") or ""),
                    str(invocation.arguments.get("message") or ""),
                )
            )
        raise refused_before_execution(
            InvalidToolArguments(
                f"unsupported agent messaging capability {invocation.tool_name!r}"
            )
        )


def _spec(name: str, description: str, properties: dict[str, Any]) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": sorted(properties),
            "additionalProperties": False,
        },
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.LOCAL_READ,
        budget_class="artifact_query",
        uses_execution_capacity=False,
    )


def agent_message_specs() -> dict[str, ToolSpec]:
    specs = [
        _spec(
            "list_agents",
            "List independent main agents in this project and any unread messages "
            "they sent you. Subagents and archived conversations are excluded.",
            {},
        ),
        _spec(
            "send_agent_message",
            "Send a concise finding, request, or coordination decision to another "
            "independent main agent in this project. This starts an idle Butler "
            "conversation; any other idle agent reads it on its next turn.",
            {
                "session_id": {
                    "type": "string",
                    "description": "Recipient session_id returned by list_agents.",
                },
                "message": {
                    "type": "string",
                    "description": "Self-contained content; the peer cannot see this conversation.",
                },
            },
        ),
        _spec(
            "read_agent_messages",
            "Read messages from peer main agents that you have not received yet.",
            {},
        ),
    ]
    return {spec.name: spec for spec in specs}


def agent_message_components(
    service: AgentMessageService,
    *,
    engagement_id: str,
    workspace: Path,
    scope: ScopePolicy | None = None,
) -> RuntimeToolComponents:
    return RuntimeToolComponents(
        broker=AgentMessageBroker(service),
        scope=require_project_scope(scope, "Agent message"),
        workspace=workspace,
        specs=agent_message_specs(),
        runtime_digest=AGENT_MESSAGE_TOOLS_CONTRACT,
    )


def contract_digest_segment(segment: str) -> str:
    """One segment of a recorded runtime digest, with the agent-message
    tools' pre-version fingerprint read as contract version 1."""

    if _LEGACY_AGENT_MESSAGE_DIGEST.fullmatch(segment):
        return AGENT_MESSAGE_TOOLS_CONTRACT
    return segment


__all__ = [
    "AGENT_MESSAGE_ROUTING_INSTRUCTIONS",
    "AGENT_MESSAGE_TOOLS_CONTRACT",
    "AGENT_MESSAGE_TOOL_NAMES",
    "READ_WAIT_DEFAULT_SECONDS",
    "AgentMessageBroker",
    "AgentMessageService",
    "agent_message_components",
    "agent_message_specs",
    "contract_digest_segment",
]
