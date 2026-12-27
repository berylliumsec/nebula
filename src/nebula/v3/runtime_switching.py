"""Revision-fenced runtime selection shared by messages and Core-owned goals."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import select

from .runtime_holds import routable
from .stored_entities import decode_stored
from .chat_turn_headers import session_turn_headers
from .database import EntityRow
from .diagnostics import create_diagnostic_task
from .domain import ChatBackend, ChatMessage, ChatSession, ProviderProfile
from .storage import ConflictError, NotFoundError, has_running_subagent_descendant

if TYPE_CHECKING:
    from .harnesses import HarnessRuntimeService

# Marks a queued message that takes the chat's settings when it is sent.
FOLLOWS_CHAT_SETTINGS = "follows_chat_settings"


class RuntimeSwitchService:
    def __init__(self, chat) -> None:
        self.chat = chat
        self.store = chat.store
        self.harness_runtime: HarnessRuntimeService | None = None
        self._pending: set[str] = set()
        self._tasks: dict[str, asyncio.Task] = {}
        self._dirty: set[str] = set()
        self._stopping = False

    async def startup(self) -> None:
        self._stopping = False
        await self.reconcile()

    async def reconcile(self) -> None:
        for session in await self.store.find_entities(
            ChatSession, {"metadata.pending_runtime_switch.status": "waiting_for_idle"}
        ):
            self._pending.add(session.id)
            self.schedule({session.id})

    async def shutdown(self) -> None:
        self._stopping = True
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks.values()))

    def schedule(self, session_ids) -> None:
        if self._stopping:
            return
        for session_id in set(session_ids) & self._pending:
            task = self._tasks.get(session_id)
            if task is not None and not task.done():
                self._dirty.add(session_id)
                continue
            task = create_diagnostic_task(
                self.settle(session_id),
                feature="chat",
                event_code="chat.runtime_switch_activation",
                failure_message="A pending runtime switch could not be activated.",
                name="nebula-runtime-switch",
            )
            self._tasks[session_id] = task

            def finished(_, selected=session_id):
                self._tasks.pop(selected, None)
                if selected in self._dirty:
                    self._dirty.discard(selected)
                    self.schedule({selected})

            task.add_done_callback(finished)

    @staticmethod
    async def busy_reason(
        database, session: ChatSession, binding: dict | None = None
    ) -> str | None:
        """Read under the caller's transaction; a blocked goal alone is idle.

        ``binding`` is the runtime about to be selected. Running subagents do
        not hold one on the chat's own harness profile: each keeps the session,
        model and tools it started with, and reports to the conversation.
        """
        if any(
            header.status and RuntimeSwitchService._pending_header(header)
            for header in await session_turn_headers(database, session.id)
        ):
            return "Waiting for the current response, approval, or interrupted-turn recovery."
        goal_payloads = await database.scalars(
            select(EntityRow.payload).where(
                EntityRow.kind == "chat_goals", EntityRow.chat_session_id == session.id
            )
        )
        if any(payload.get("execution_claim_id") for payload in goal_payloads):
            return "Waiting for the current goal turn to release its claim."
        same_account = (
            binding is not None
            and session.backend == binding["backend"] == ChatBackend.HARNESS
            and session.harness_profile_id == binding["harness_profile_id"]
        )
        try:
            if not same_account and await has_running_subagent_descendant(
                database, session.engagement_id, session.id
            ):
                return "Waiting for this conversation’s subagents to finish."
        except ConflictError:
            return "Review this conversation’s inconsistent subagent ancestry."
        queues = await database.scalars(
            select(EntityRow.payload).where(
                EntityRow.kind == "chat_queues", EntityRow.chat_session_id == session.id
            )
        )
        if any(
            item.get("status") not in {"complete", "cancelled"}
            # Butler's waiting message takes the chat's settings when it is
            # sent, so it goes after the switch instead of holding it.
            and not (
                item.get(FOLLOWS_CHAT_SETTINGS)
                and item.get("status") in {"queued", "needs_review"}
            )
            for queue in queues
            for item in queue.get("items", [])
        ):
            return "Waiting for saved follow-ups to finish or be removed."
        if session.backend == ChatBackend.HARNESS and session.harness_session_id:
            active = await database.scalar(
                select(EntityRow.id)
                .where(
                    EntityRow.kind == "harness_turns",
                    EntityRow.harness_session_id == session.harness_session_id,
                    EntityRow.payload["status"]
                    .as_string()
                    .in_(["queued", "running", "waiting_approval"]),
                )
                .limit(1)
            )
            if active:
                return "Waiting for the native harness turn to finish."
        return None

    @staticmethod
    def _pending_header(header) -> bool:
        # Keep one authoritative definition of recoverable/claimed turn state.
        from .chat import ChatService

        return ChatService._header_is_pending(header)

    async def reason(
        self, session: ChatSession, binding: dict | None = None
    ) -> str | None:
        async with self.store.database.session() as database:
            return await self.busy_reason(database, session, binding)

    @staticmethod
    def binding(settings: dict) -> dict:
        harness = settings["backend"] == "harness"
        return {
            "backend": ChatBackend.HARNESS if harness else ChatBackend.PROVIDER,
            "harness_profile_id": settings["profile_id"] if harness else None,
            "harness_session_id": None,
            "provider_profile_id": None if harness else settings["profile_id"],
            "model": settings["model"],
        }

    @staticmethod
    def normalize_metadata(
        session, metadata, binding, *, preserve_selection=False, chosen=()
    ):
        """Bind the settings to the new runtime.

        A harness chat's carried provider choices are reset when it moves to a
        provider; the ones this request names (``chosen``) are kept.
        """
        metadata = dict(metadata)
        metadata.pop("pending_runtime_switch", None)
        backend = binding["backend"]
        metadata["assistant_config"] = {
            **metadata.get("assistant_config", {}),
            "backend": backend.value if isinstance(backend, ChatBackend) else backend,
            "profile_id": binding["harness_profile_id"]
            if backend == ChatBackend.HARNESS
            else binding["provider_profile_id"],
            "model": binding["model"],
        }
        if (
            session.backend == ChatBackend.HARNESS
            and binding["backend"] == ChatBackend.PROVIDER
            and preserve_selection
        ):
            # A routed selection names its MCP, hook and subagent choices;
            # only the harness-only options do not carry over.
            reset = {
                "harness_reasoning_effort": None,
                "harness_service_tier": None,
                "harness_mode": None,
                "harness_cyber_access_program": None,
            }
            metadata["assistant_config"] = {
                **metadata.get("assistant_config", {}),
                **reset,
            }
        elif (
            session.backend == ChatBackend.HARNESS
            and binding["backend"] == ChatBackend.PROVIDER
        ):
            if "allow_subagents" not in chosen:
                metadata.pop("provider_subagent", None)
            reset = {
                "allow_subagents": False,
                "mcp_server_ids": [],
                "hook_ids": [],
                "reasoning_effort": None,
                "harness_reasoning_effort": None,
                "harness_service_tier": None,
                "harness_mode": None,
                "harness_cyber_access_program": None,
            }
            reset = {k: v for k, v in reset.items() if k not in chosen}
            metadata.update(
                {k: v for k, v in reset.items() if not k.startswith("harness_")}
            )
            metadata["assistant_config"] = {
                **metadata.get("assistant_config", {}),
                **reset,
            }
        return metadata

    @staticmethod
    def metadata_changes(before: dict, after: dict) -> list[dict]:
        """Persist selection changes rather than a copy of the chat's state."""
        changes = []

        def compare(old, new, prefix=()):
            for key in sorted(old.keys() | new.keys()):
                if not prefix and key == "pending_runtime_switch":
                    continue
                if key == "assistant_config" and not prefix:
                    compare(old.get(key, {}), new.get(key, {}), (key,))
                elif (key in old) != (key in new) or old.get(key) != new.get(key):
                    changes.append(
                        {
                            "path": [*prefix, key],
                            "before_present": key in old,
                            "before": deepcopy(old.get(key)),
                            "after_present": key in new,
                            "after": deepcopy(new.get(key)),
                        }
                    )

        compare(before, after)
        return changes

    @staticmethod
    def pending_metadata(session, pending):
        changes = pending.get("metadata_changes")
        if not isinstance(changes, list):
            raise ValueError(
                "Review and save this older pending runtime selection again."
            )
        metadata = deepcopy(session.metadata)
        metadata.pop("pending_runtime_switch", None)
        for change in changes:
            path = change["path"]
            if len(path) not in {1, 2} or (
                len(path) == 2 and path[0] != "assistant_config"
            ):
                raise ValueError("Review this invalid pending runtime selection.")
            target = metadata
            if len(path) == 2:
                target = metadata.setdefault("assistant_config", {})
            key = path[-1]
            actual = (key in target, target.get(key))
            before = (change["before_present"], change["before"])
            after = (change["after_present"], change["after"])
            if actual != before and actual != after:
                raise ValueError(
                    "Assistant settings changed while waiting. Review the runtime selection."
                )
            if change["after_present"]:
                target[key] = deepcopy(change["after"])
            else:
                target.pop(key, None)
        return metadata

    async def selection_dependencies(self, session, selected) -> dict[str, int]:
        """Fence the database records read by selection validation at commit."""
        from .domain import Engagement, HarnessProfile, McpServerProfile, ScopePolicy

        revisions = {session.id: session.revision}

        async def read(model, entity_id):
            entity = await self.store.get(model, entity_id)
            revisions[entity.id] = entity.revision
            return entity

        project = await read(Engagement, session.engagement_id)
        if project.scope_policy_id:
            await read(ScopePolicy, project.scope_policy_id)
        await read(
            HarnessProfile if selected["backend"] == "harness" else ProviderProfile,
            selected["profile_id"],
        )
        for identity in selected["mcp_server_ids"]:
            await read(McpServerProfile, identity)
        if selected["allow_subagents"]:
            for key, model in (
                ("subagent_provider_id", ProviderProfile),
                ("subagent_harness_profile_id", HarnessProfile),
            ):
                if selected[key]:
                    await read(model, selected[key])
        return revisions

    async def select(
        self,
        session: ChatSession,
        metadata: dict,
        binding: dict,
        *,
        expected_revision: int,
        confirmation_token=None,
        max_output_tokens=None,
        confirmation_revision=None,
        preserve_selection=False,
        chosen=(),
        reviewed=None,
        accept_compaction=False,
    ) -> ChatSession:
        """Save a runtime selection, or keep it pending while the chat is busy.

        ``accept_compaction`` confirms a needed context compaction on the
        caller's authority, as the operator's confirmation would: the
        operator's Goal models setting passes it for the switches it makes.

        ``reviewed`` is a preflight the caller just ran for this selection. It
        stands in for the review here only when it reviewed the same request
        and every record it read still has the revision fenced at commit.
        """
        from .chat import ChatConfigurationError, ChatRuntimeSwitchPreflightRequest

        if session.metadata.get("side_chat") or session.metadata.get(
            "temporary_assistant"
        ):
            raise ChatConfigurationError(
                "Switch the runtime from a saved main conversation."
            )
        if session.metadata.get("archived_at"):
            raise ChatConfigurationError(
                "Unarchive this conversation before switching its runtime."
            )
        from .chat_assistant_config import (
            chat_assistant_config,
            validate_chat_assistant_selection,
        )

        binding = {**binding, "backend": ChatBackend(binding["backend"])}
        metadata = self.normalize_metadata(
            session,
            metadata,
            binding,
            preserve_selection=preserve_selection,
            chosen=chosen,
        )
        selected_session = session.model_copy(update={**binding, "metadata": metadata})
        selected = await chat_assistant_config(self.store, selected_session)
        dependencies = await self.selection_dependencies(session, selected)
        await validate_chat_assistant_selection(
            self.store,
            selected_session,
            selected,
            workspace_resolver=self.chat.workspace_resolver,
        )
        if binding["backend"] == ChatBackend.PROVIDER:
            proposed = ChatRuntimeSwitchPreflightRequest(
                provider_id=binding["provider_profile_id"],
                model=binding["model"],
                tools_enabled=bool(metadata.get("tools_enabled")),
                expected_session_revision=expected_revision,
                max_output_tokens=max_output_tokens,
            )
            if reviewed is not None and reviewed.reviewed(
                proposed, confirmation_revision, dependencies
            ):
                preflight = reviewed
            else:
                preflight = await self.store.database.read_only_or_write(
                    lambda: self.chat.runtime_switch_preflight(
                        session.id,
                        proposed,
                        _confirmation_revision=confirmation_revision,
                    )
                )
            if not preflight.compatible:
                raise ChatConfigurationError(
                    preflight.reason or "The selected provider is incompatible."
                )
            if preflight.requires_compaction_confirmation and accept_compaction:
                confirmation_token = preflight.confirmation_token
            if (
                preflight.requires_compaction_confirmation
                and confirmation_token != preflight.confirmation_token
            ):
                raise ChatConfigurationError(
                    "Review and confirm context compaction before switching runtimes."
                )
        async with self.store.transaction(immediate=True) as transaction:
            rows = (
                await transaction.session.scalars(
                    select(EntityRow)
                    .where(EntityRow.id.in_(dependencies))
                    .order_by(EntityRow.id)
                    .with_for_update()
                )
            ).all()
            if len(rows) != len(dependencies) or any(
                row.revision != dependencies[row.id] for row in rows
            ):
                raise ConflictError(
                    "Runtime settings changed during validation; review the selection again."
                )
            row = next((item for item in rows if item.id == session.id), None)
            if row is None or row.revision != expected_revision:
                raise ConflictError(
                    "Conversation changed; reload its runtime settings."
                )
            current = decode_stored(ChatSession, row.payload)
            reason = await self.busy_reason(transaction.session, current, binding)
            # Provider turn snapshots already protect an in-flight response from
            # same-provider model/effort changes, retaining that existing behavior.
            same_provider = (
                current.backend == binding["backend"] == ChatBackend.PROVIDER
                and current.provider_profile_id == binding["provider_profile_id"]
            )
            if reason and not same_provider:
                desired = {
                    "id": uuid4().hex,
                    "status": "waiting_for_idle",
                    "reason": reason,
                    "binding": {
                        k: (v.value if isinstance(v, ChatBackend) else v)
                        for k, v in binding.items()
                    },
                    "metadata_changes": self.metadata_changes(
                        current.metadata, metadata
                    ),
                    "confirmation_token": confirmation_token,
                    "confirmation_revision": expected_revision,
                    "activation_revision": expected_revision + 1,
                    "max_output_tokens": max_output_tokens,
                    **({"preserve_selection": True} if preserve_selection else {}),
                    **({"chosen": sorted(chosen)} if chosen else {}),
                }
                changes = {
                    "metadata": {**current.metadata, "pending_runtime_switch": desired}
                }
            else:
                if binding["backend"] == ChatBackend.HARNESS:
                    if self.harness_runtime is None:
                        raise ChatConfigurationError(
                            "Harness runtime is unavailable for this conversation."
                        )
                    harness_session = await self.harness_runtime.create_session(
                        engagement_id=current.engagement_id,
                        profile_id=binding["harness_profile_id"],
                        model=binding["model"],
                        mcp_server_ids=selected["mcp_server_ids"],
                        reasoning_effort=selected["harness_reasoning_effort"],
                        service_tier=selected["harness_service_tier"],
                        cyber_access_program=(
                            None
                            if selected["harness_cyber_access_program"] == "automatic"
                            else selected["harness_cyber_access_program"]
                        ),
                        tools_enabled=selected["tools_enabled"],
                        control_assistant=current.metadata.get("control_assistant")
                        is True,
                        transaction=transaction,
                    )
                    binding["harness_session_id"] = harness_session.id
                    metadata["harness_runtime_options"] = harness_session.metadata[
                        "runtime_options"
                    ]
                    # The new vendor session knows none of this conversation; its
                    # first accepted prompt carries it. An empty chat has none.
                    metadata["harness_context_handoff_pending"] = (
                        await transaction.session.scalar(
                            select(EntityRow.id)
                            .where(
                                EntityRow.kind == ChatMessage.entity_kind,
                                EntityRow.chat_session_id == session.id,
                            )
                            .limit(1)
                        )
                        is not None
                    )
                changes = {**binding, "metadata": metadata}
            saved = await transaction.update(
                ChatSession, session.id, changes, expected_revision=expected_revision
            )
        if saved.metadata.get("pending_runtime_switch"):
            self._pending.add(session.id)
            self.schedule({session.id})
        else:
            self._pending.discard(session.id)
        return saved

    async def _route_goal(self, session_id: str) -> None:
        """Goal runtime routing at the boundary before a goal's next turn.

        Every goal dispatch and continuation settles here first, so the stage
        read now is the one the next turn runs under. It never switches a
        busy chat and does nothing while routing is off.
        """

        from .diagnostics import record_caught_exception
        from .goal_runtime_routing import evaluate_goal_runtime_route

        try:
            await evaluate_goal_runtime_route(self.store, session_id)
        except NotFoundError:  # diagnostic-expected: settle reports the missing chat.
            return
        except Exception as exc:
            # Routing never blocks a turn: the goal keeps its runtime.
            record_caught_exception(
                "chat",
                "chat.goal.runtime_routing_failed",
                "Goal runtime routing could not be evaluated; the goal keeps its runtime.",
                exc,
                stage="goal-runtime-routing",
            )

    async def _review(self, session, pending, reason):
        pending = {**pending, "status": "needs_review", "reason": reason}
        try:
            await self.store.update(
                ChatSession,
                session.id,
                {"metadata": {**session.metadata, "pending_runtime_switch": pending}},
                expected_revision=session.revision,
            )
            self._pending.discard(session.id)
        except (
            ConflictError
        ):  # diagnostic-expected: a newer operator choice owns the next activation.
            return

    async def settle(
        self, session_id: str, *, explicit: bool = False
    ) -> ChatSession | None:
        from .chat import ChatConfigurationError

        await self._route_goal(session_id)
        try:
            session = await self.store.get(ChatSession, session_id)
        except NotFoundError:  # diagnostic-expected: deleting a conversation also discards its pending switch.
            self._pending.discard(session_id)
            return None
        pending = session.metadata.get("pending_runtime_switch")
        if not isinstance(pending, dict):
            self._pending.discard(session_id)
            saved = session.metadata.get("assistant_config")
            if (
                explicit
                and isinstance(saved, dict)
                and saved.get("backend") != session.backend.value
            ):
                from .chat_assistant_config import (
                    ChatAssistantConfigPatch,
                    update_chat_assistant_config,
                )

                session = await update_chat_assistant_config(
                    self.store,
                    session,
                    ChatAssistantConfigPatch(
                        backend=saved["backend"],
                        profile_id=saved["profile_id"],
                        model=saved["model"],
                    ),
                    expected_revision=session.revision,
                    workspace_resolver=self.chat.workspace_resolver,
                )
                return (
                    None if session.metadata.get("pending_runtime_switch") else session
                )
            return session
        if pending.get("status") == "needs_review":
            return None
        binding = pending["binding"]
        if await self.reason(session, binding):
            return None
        # A queued harness selection was validated by the shared settings writer;
        # its advertised profile/model must still be available at activation.
        try:
            metadata = self.pending_metadata(session, pending)
            if binding["backend"] == "harness":
                from .domain import HarnessProfile

                profile = await self.store.get(
                    HarnessProfile, binding["harness_profile_id"]
                )
                if (
                    not routable(profile)
                    or binding["model"] not in profile.capabilities.models
                ):
                    await self._review(
                        session,
                        pending,
                        "The selected harness/model changed. Review the runtime switch.",
                    )
                    return None
            saved = await self.select(
                session,
                metadata,
                binding,
                expected_revision=session.revision,
                confirmation_token=pending.get("confirmation_token"),
                max_output_tokens=pending.get("max_output_tokens"),
                confirmation_revision=pending.get("confirmation_revision")
                if session.revision == pending.get("activation_revision")
                else None,
                preserve_selection=pending.get("preserve_selection") is True,
                chosen=pending.get("chosen") or (),
            )
            return None if saved.metadata.get("pending_runtime_switch") else saved
        except ConflictError:  # diagnostic-expected: another turn or runtime selection won the revision claim.
            return None
        except (ChatConfigurationError, NotFoundError, ValueError) as exc:
            # diagnostic-expected: invalidated target/consent is retained for explicit review, never executed on an old backend.
            await self._review(session, pending, str(exc))
            return None
