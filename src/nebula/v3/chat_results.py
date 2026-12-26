"""Bounded chat projections; never synthesize artifacts from model claims."""

import re
import asyncio
from hashlib import sha256
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select
from .stored_entities import decode_stored
from .artifacts import ArtifactStoreError
from .database import EntityRow
from .domain import (
    Artifact,
    ChatMessage,
    message_is_replaced,
    ChatSession,
    ChatTurn,
    KnowledgeSource,
    ToolCall,
)
from .storage import NotFoundError


def results_router(store, artifacts):
    router = APIRouter(tags=["chat"])

    @router.get("/chat/projects/{project_id}/sources/{source_id}/preview")
    async def source_preview(project_id: str, source_id: str):
        source = await store.get(KnowledgeSource, source_id)
        if source.engagement_id != project_id or not source.artifact_id:
            raise NotFoundError("Retained source is unavailable in this project")
        artifact = await store.get(Artifact, source.artifact_id)
        if artifact.engagement_id != project_id or artifacts is None:
            raise NotFoundError("Source artifact is unavailable")
        if artifact.size > 25_000_000:
            raise HTTPException(413, "Select a smaller source or a bounded excerpt")
        from .knowledge import extract_document

        document = await asyncio.to_thread(
            extract_document,
            await asyncio.to_thread(artifacts.read, artifact),
            filename=artifact.filename or source.name,
            media_type=artifact.media_type,
        )
        text = "\n\n".join(section.text for section in document.sections)
        selected = text[:20_000]
        return {
            "text": selected,
            "truncated": len(text) > len(selected),
            "sha256": sha256(selected.encode()).hexdigest(),
            "label": source.name,
        }

    @router.get("/chat/sessions/{session_id}/results")
    async def results(
        session_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=40, ge=1, le=100),
    ):
        session = await store.get(ChatSession, session_id)
        async with store.database.session() as database:
            page = [
                decode_stored(ChatMessage, row.payload)
                for row in (
                    await database.scalars(
                        select(EntityRow)
                        .where(
                            EntityRow.kind == "chat_messages",
                            EntityRow.engagement_id == session.engagement_id,
                            EntityRow.chat_session_id == session_id,
                        )
                        .order_by(EntityRow.payload["sequence"].as_integer())
                        .offset(offset)
                        .limit(limit + 1)
                    )
                )
            ]
            # Offsets count stored rows, retracted ones included, so decide
            # whether another page exists before edited-away messages are
            # filtered out.
            has_more = len(page) > limit
            messages = [
                message for message in page[:limit] if not message_is_replaced(message)
            ]
            calls = [
                decode_stored(ToolCall, row.payload)
                for row in (
                    await database.scalars(
                        select(EntityRow).where(
                            EntityRow.kind == "tool_calls",
                            EntityRow.engagement_id == session.engagement_id,
                            EntityRow.chat_session_id == session_id,
                        )
                    )
                )
            ]
        items = []
        for message in messages:
            if message.role.value != "assistant":
                continue
            for index, block in enumerate(message.content_blocks):
                if block.type in ("artifact", "image", "code"):
                    if block.artifact_id or block.type == "code":
                        items.append(
                            {
                                "id": f"{message.id}-block-{index}",
                                "message_id": message.id,
                                "kind": block.type,
                                "label": block.alt
                                or block.language
                                or "Retained output",
                                "artifact_id": block.artifact_id,
                                "text": block.text,
                            }
                        )
            for index, match in enumerate(
                re.finditer(r"```([^\n]*)\n([\s\S]*?)```", message.content)
            ):
                items.append(
                    {
                        "id": f"{message.id}-code-{index}",
                        "message_id": message.id,
                        "kind": "code",
                        "label": match[1] or "Code excerpt",
                        "text": match[2],
                        "artifact_id": None,
                    }
                )
            turn_id = message.metadata.get("harness_turn_id")
            if turn_id and artifacts is not None:
                async with store.database.session() as database:
                    diffs = [
                        decode_stored(Artifact, row.payload)
                        for row in (
                            await database.scalars(
                                select(EntityRow).where(
                                    EntityRow.kind == "artifacts",
                                    EntityRow.engagement_id == session.engagement_id,
                                    EntityRow.payload["source"].as_string()
                                    == "harness-file-diff",
                                    EntityRow.payload["metadata"][
                                        "harness_turn_id"
                                    ].as_string()
                                    == turn_id,
                                )
                            )
                        )
                    ]
                for diff in diffs:
                    try:
                        with artifacts.path_for(diff).open("rb") as stream:
                            preview = stream.read(8192).decode(
                                "utf-8", errors="replace"
                            )
                    except (
                        OSError,
                        ArtifactStoreError,
                    ):  # diagnostic-expected: one pruned or mismatched diff blob must not hide the conversation's other results
                        preview = "Preview unavailable: the recorded diff artifact is missing."
                    items.append(
                        {
                            "id": diff.id,
                            "message_id": message.id,
                            "kind": "file_change",
                            "label": "Recorded file changes (bounded preview)",
                            "text": preview,
                            "artifact_id": diff.id,
                        }
                    )
            for citation in message.citations:
                items.append(
                    {
                        "id": f"{message.id}-{citation.chunk_id}",
                        "message_id": message.id,
                        "kind": "citation",
                        "label": citation.name,
                        "text": citation.excerpt,
                        "source_id": citation.source_id,
                    }
                )
            for call in calls:
                if not call.chat_turn_id:
                    continue
                try:
                    turn = await store.get(ChatTurn, call.chat_turn_id)
                except NotFoundError:  # diagnostic-expected: optional or removed historical record remains unavailable
                    continue
                if turn.final_message_id == message.id:
                    items.append(
                        {
                            "id": call.id,
                            "message_id": message.id,
                            "kind": "tool",
                            "label": call.tool_name,
                            "tool_call_id": call.id,
                            "artifact_id": call.result_artifact_id,
                            "status": call.status,
                            "text": call.error,
                        }
                    )
        return {
            "items": items,
            "next_offset": offset + limit if has_more else None,
        }

    @router.get("/chat/sessions/{session_id}/context-sources")
    async def context_sources(session_id: str, offset: int = Query(default=0, ge=0)):
        session = await store.get(ChatSession, session_id)
        async with store.database.session() as database:
            rows = await database.scalars(
                select(EntityRow)
                .where(
                    EntityRow.kind == "chat_messages",
                    EntityRow.engagement_id == session.engagement_id,
                    EntityRow.chat_session_id == session_id,
                )
                .order_by(EntityRow.payload["sequence"].as_integer().desc())
                .offset(offset)
                .limit(41)
            )
            page = [decode_stored(ChatMessage, row.payload) for row in rows]
            has_more = len(page) > 40
            messages = [
                message for message in page[:40] if not message_is_replaced(message)
            ]
        from .chat import (
            _CHAT_INSTRUCTIONS,
            _CHAT_TOOL_INSTRUCTIONS,
            _CHAT_TOOL_RESULT_INSTRUCTIONS,
        )

        return {
            "items": [
                {
                    "message_id": m.id,
                    "sequence": m.sequence,
                    "attachments": m.metadata.get("context_attachments", []),
                    "operator_decisions": m.metadata.get("operator_decisions", []),
                }
                for m in messages
                if m.metadata.get("context_attachments")
                or m.metadata.get("operator_decisions")
            ],
            "next_offset": offset + 40 if has_more else None,
            "core_instructions": (
                _CHAT_TOOL_INSTRUCTIONS
                + "\n\nFinal synthesis policy:\n"
                + _CHAT_TOOL_RESULT_INSTRUCTIONS
                if session.metadata.get("tools_enabled")
                else _CHAT_INSTRUCTIONS
            )
            if session.backend.value == "provider"
            else None,
            "instruction_note": "Core assistant policy; retrieval and operator context are additional inputs."
            if session.backend.value == "provider"
            else "Harness internal instructions are not fully exposed to Nebula.",
        }

    return router
