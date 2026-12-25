"""Core-wide GPT-Live settings, stored in SQL and shared by every project."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter
from pydantic import Field

from .domain import ButlerVoiceSettings, NebulaModel
from .storage import ConflictError, NebulaStore


class ButlerVoiceSettingsUpdate(NebulaModel):
    expected_revision: int = Field(ge=0)
    auto_pause_seconds: Literal[10, 20, 30, 60]


async def voice_settings(store: NebulaStore) -> ButlerVoiceSettings | None:
    return next(iter((await store.list_entities(ButlerVoiceSettings, limit=1))), None)


def _response(settings: ButlerVoiceSettings) -> dict[str, int]:
    return {
        "auto_pause_seconds": settings.auto_pause_seconds,
        "revision": settings.revision,
    }


def voice_settings_router(store: NebulaStore) -> APIRouter:
    router = APIRouter(prefix="/voice", tags=["voice"])

    @router.get("/settings")
    async def get_voice_settings() -> dict[str, int]:
        settings = await voice_settings(store)
        if settings is None:
            return {"auto_pause_seconds": 20, "revision": 0}
        return _response(settings)

    @router.patch("/settings")
    async def update_voice_settings(
        request: ButlerVoiceSettingsUpdate,
    ) -> dict[str, int]:
        current = await voice_settings(store)
        if current is None:
            if request.expected_revision != 0:
                raise ConflictError("voice settings revision conflict")
            try:
                saved = await store.create(
                    ButlerVoiceSettings(
                        id="butler-voice", auto_pause_seconds=request.auto_pause_seconds
                    )
                )
            except ConflictError:
                raise ConflictError("voice settings revision conflict")
        else:
            saved = await store.update(
                ButlerVoiceSettings,
                current.id,
                {"auto_pause_seconds": request.auto_pause_seconds},
                expected_revision=request.expected_revision,
            )
        return _response(saved)

    return router
