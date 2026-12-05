"""Operator holds on one provider or harness profile.

A hold says "route no work here" without unconfiguring the runtime. The
profile keeps its credential, sign-in, models and health checks, and appears
in Settings marked as held, but Core starts nothing new on it: no chat turn,
queued follow-up, goal continuation, subagent, failover, Butler pick,
scheduled run or review. Turns already running finish. Releasing the hold
makes the profile routable again at once.

Every selection point asks ``routable(profile)`` instead of reading
``profile.enabled`` directly, so a held profile is skipped by automatic
choices and refused, with the hold's reason, when a chat is pinned to it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from .domain import HarnessProfile, ProviderProfile, RuntimeHold, utc_now
from .storage import revise_latest

RuntimeProfile = ProviderProfile | HarnessProfile


def held(profile: Any) -> bool:
    """True when an operator hold keeps work off this profile."""

    return getattr(profile, "hold", None) is not None


def routable(profile: Any) -> bool:
    """True when Core may start new work on this provider or harness."""

    return bool(profile.enabled) and not held(profile)


def unavailable_detail(profile: Any, noun: str | None = None) -> str | None:
    """Why no new work may start on ``profile``, or None when it may.

    ``noun`` overrides the label, for example ``"provider 'x'"``.
    """

    label = noun or _label(profile)
    if not profile.enabled:
        return f"{label} is disabled"
    hold = getattr(profile, "hold", None)
    if hold is not None:
        reason = f": {hold.reason}" if hold.reason else ""
        return f"{label} is on hold{reason}. Release the hold in Settings to use it"
    return None


def _label(profile: Any) -> str:
    kind = "harness" if isinstance(profile, HarnessProfile) else "provider"
    return f"{kind} {profile.id!r}"


class RuntimeHoldPlace(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str | None = Field(default=None, max_length=500)


async def place_hold(
    store: Any,
    model: type[RuntimeProfile],
    profile_id: str,
    body: RuntimeHoldPlace,
    *,
    actor_id: str | None = None,
) -> RuntimeProfile:
    """Hold one profile. Placing it again updates only the reason."""

    def plan(current: RuntimeProfile) -> dict[str, Any] | None:
        reason = body.reason or None
        if current.hold is not None:
            if current.hold.reason == reason:
                return None
            hold = current.hold.model_copy(update={"reason": reason})
        else:
            hold = RuntimeHold(reason=reason, placed_at=utc_now(), placed_by=actor_id)
        return {"hold": hold.model_dump(mode="python")}

    return await revise_latest(store, model, profile_id, plan)


async def release_hold(
    store: Any, model: type[RuntimeProfile], profile_id: str
) -> RuntimeProfile:
    """Release the hold. Releasing a profile that is not held is a no-op."""

    def plan(current: RuntimeProfile) -> dict[str, Any] | None:
        return None if current.hold is None else {"hold": None}

    return await revise_latest(store, model, profile_id, plan)


def runtime_holds_router(
    store: Any, actor: Callable[[], str | None] | None = None
) -> APIRouter:
    """``POST``/``DELETE`` ``/providers/{id}/hold`` and ``/harnesses/{id}/hold``."""

    router = APIRouter(tags=["runtime-holds"])

    def actor_id() -> str | None:
        return actor() if actor is not None else None

    for resource, model in (
        ("providers", ProviderProfile),
        ("harnesses", HarnessProfile),
    ):
        _mount(router, store, resource, model, actor_id)
    return router


def _mount(router, store, resource, model, actor_id) -> None:
    async def place(profile_id: str, body: RuntimeHoldPlace | None = None):
        profile = await place_hold(
            store, model, profile_id, body or RuntimeHoldPlace(), actor_id=actor_id()
        )
        return profile.model_dump(mode="json")

    async def release(profile_id: str):
        profile = await release_hold(store, model, profile_id)
        return profile.model_dump(mode="json")

    router.add_api_route(
        f"/{resource}/{{profile_id}}/hold",
        place,
        methods=["POST"],
        name=f"hold_{resource}",
    )
    router.add_api_route(
        f"/{resource}/{{profile_id}}/hold",
        release,
        methods=["DELETE"],
        name=f"release_{resource}_hold",
    )


__all__ = [
    "RuntimeHoldPlace",
    "held",
    "place_hold",
    "release_hold",
    "routable",
    "runtime_holds_router",
    "unavailable_detail",
]
