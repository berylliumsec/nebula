"""Butler night mode: when the operator sleeps, Butler stops waiting on them.

The operator sets a nightly window (local start and end time in one time
zone) and can also go to sleep or wake up by hand:

* "Go to sleep now" marks the operator asleep until the next end time;
* "I'm awake" inside the scheduled window keeps them awake until the window
  ends, and outside it clears any manual sleep.

While asleep, every Butler turn (chat, harness chat, scheduled check, Core
event) carries a short note saying the operator cannot answer until the wake
time, plus the operator's own optional instructions for the night. The note
rides with the turn's reference material, so instructions stay byte-stable
for the provider's prompt cache. With ``hold_alerts`` the phone alert
dispatcher sends nothing while asleep; incidents still open at wake time
arrive then (grouped when there are several).

The row changes only through the routes here (``/butler/night-mode``).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field

from .database import EntityRow
from .domain import ButlerNightMode, utc_now
from .storage import NebulaStore
from .stored_entities import decode_stored

NIGHT_MODE_ID = "butler-night-mode"
_MINUTE = timedelta(minutes=1)
_CLOCK = r"^([01]\d|2[0-3]):[0-5]\d$"


class NightModeError(ValueError):
    """The saved values cannot describe a night."""


class NightModeConflict(ValueError):
    """The setting changed after the caller loaded it."""


class NightModeUpdate(BaseModel):
    schedule_enabled: bool
    start: str = Field(pattern=_CLOCK)
    end: str = Field(pattern=_CLOCK)
    timezone: str = Field(min_length=1, max_length=100)
    hold_alerts: bool
    instructions: str = Field(default="", max_length=2000)
    expected_revision: int = Field(ge=0)


class NightModeToggle(BaseModel):
    state: Literal["asleep", "awake"]


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise NightModeError(f"Unknown time zone {name!r}") from exc


def _clock(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _occurrence(day: date, clock: str, zone: ZoneInfo) -> datetime:
    """When local ``clock`` comes on ``day``, in UTC: once, also when it changes.

    A time the autumn change repeats counts the first time. One the spring
    change skips counts as the moment the clock jumps past it.
    """

    at = datetime.combine(day, _clock(clock), tzinfo=zone).astimezone(UTC)
    wanted = datetime.combine(day, _clock(clock))
    if at.astimezone(zone).replace(tzinfo=None) != wanted:
        while (at - _MINUTE).astimezone(zone).replace(tzinfo=None) >= wanted:
            at -= _MINUTE
    return at


def _next_at(clock: str, zone: ZoneInfo, now: datetime) -> datetime:
    """The first local ``clock`` time strictly after ``now``, in UTC."""

    day = now.astimezone(zone).date()
    today = _occurrence(day, clock, zone)
    return today if today > now else _occurrence(day + timedelta(days=1), clock, zone)


def _moved_wake(
    clock: str, zone: ZoneInfo, previous: datetime, now: datetime
) -> datetime | None:
    """Where a wake time moves when the night's end changes, or None if the
    new time has already passed: the occurrence nearest the earlier one, so
    waking earlier never means sleeping until the next day."""

    day = previous.astimezone(zone).date()
    moved = min(
        (
            _occurrence(day + timedelta(days=offset), clock, zone)
            for offset in (-1, 0, 1)
        ),
        key=lambda at: abs(at - previous),
    )
    return moved if moved > now else None


def _in_window(mode: ButlerNightMode, zone: ZoneInfo, now: datetime) -> bool:
    # Inside the night, its end comes before the next start. Comparing moments
    # instead of clock times keeps one night whole when an hour repeats.
    return _next_at(mode.end, zone, now) < _next_at(mode.start, zone, now)


def night_status(
    mode: ButlerNightMode | None, now: datetime | None = None
) -> dict[str, Any]:
    """Whether the operator is asleep now, why, and until when."""

    now = now or utc_now()
    asleep_until: datetime | None = None
    source: Literal["manual", "schedule"] | None = None
    asleep = False
    next_start: datetime | None = None
    if mode is not None:
        zone = _zone(mode.timezone)
        scheduled = mode.schedule_enabled and _in_window(mode, zone, now)
        if mode.manual and mode.manual_until and mode.manual_until > now:
            source = "manual"
            asleep = mode.manual == "asleep"
            asleep_until = mode.manual_until if asleep else None
        elif scheduled:
            source = "schedule"
            asleep = True
            asleep_until = _next_at(mode.end, zone, now)
        if mode.schedule_enabled and not asleep:
            next_start = _next_at(mode.start, zone, now)
            if mode.manual == "awake" and mode.manual_until and next_start < mode.manual_until:
                next_start = _next_at(mode.start, zone, mode.manual_until)
    return {
        "asleep": asleep,
        "source": source,
        "until": asleep_until,
        "next_start": next_start,
    }


async def read_night_mode(store: NebulaStore) -> ButlerNightMode | None:
    return await store.find_entity(ButlerNightMode, "id", NIGHT_MODE_ID)


def _snapshot(mode: ButlerNightMode | None) -> dict[str, Any]:
    current = mode or ButlerNightMode(id=NIGHT_MODE_ID)
    return {
        "schedule_enabled": current.schedule_enabled,
        "start": current.start,
        "end": current.end,
        "timezone": current.timezone,
        "hold_alerts": current.hold_alerts,
        "instructions": current.instructions,
        "revision": mode.revision if mode else 0,
        "status": night_status(mode),
    }


async def night_mode_snapshot(store: NebulaStore) -> dict[str, Any]:
    return _snapshot(await read_night_mode(store))


async def _write(store: NebulaStore, change: Any, expected: int | None = None) -> None:
    async with store.transaction(immediate=True) as transaction:
        row = await transaction.session.get(EntityRow, NIGHT_MODE_ID)
        mode = decode_stored(ButlerNightMode, row.payload) if row else None
        if expected is not None and (mode.revision if mode else 0) != expected:
            raise NightModeConflict("Night mode changed; reload before saving")
        changes = change(mode or ButlerNightMode(id=NIGHT_MODE_ID))
        if mode is None:
            await transaction.add(ButlerNightMode(id=NIGHT_MODE_ID, **changes))
        else:
            await transaction.update(
                ButlerNightMode, mode.id, changes, expected_revision=mode.revision
            )


async def save_night_mode(
    store: NebulaStore, request: NightModeUpdate
) -> dict[str, Any]:
    zone = _zone(request.timezone)
    if request.start == request.end:
        raise NightModeError("Night start and end must differ")
    changes = request.model_dump(exclude={"expected_revision"})
    changes["instructions"] = changes["instructions"].strip()
    now = utc_now()

    def change(mode: ButlerNightMode) -> dict[str, Any]:
        if (
            mode.manual_until is None
            or mode.manual_until <= now
            or (mode.end, mode.timezone) == (request.end, request.timezone)
        ):
            return changes
        # "Go to sleep now" and "I'm awake" both last until the night's end.
        until = _moved_wake(request.end, zone, mode.manual_until, now)
        return {
            **changes,
            "manual": mode.manual if until else None,
            "manual_until": until,
        }

    await _write(store, change, request.expected_revision)
    return await night_mode_snapshot(store)


async def set_asleep(
    store: NebulaStore, state: Literal["asleep", "awake"]
) -> dict[str, Any]:
    """Go to sleep until the next wake time, or wake up now."""

    now = utc_now()

    def change(mode: ButlerNightMode) -> dict[str, Any]:
        zone = _zone(mode.timezone)
        if state == "asleep":
            return {"manual": "asleep", "manual_until": _next_at(mode.end, zone, now)}
        if mode.schedule_enabled and _in_window(mode, zone, now):
            return {"manual": "awake", "manual_until": _next_at(mode.end, zone, now)}
        return {"manual": None, "manual_until": None}

    await _write(store, change)
    return await night_mode_snapshot(store)


def night_note_for(mode: ButlerNightMode | None, now: datetime | None = None) -> str:
    status = night_status(mode, now)
    if not status["asleep"] or mode is None:
        return ""
    until: datetime = status["until"]
    local = until.astimezone(_zone(mode.timezone))
    note = (
        "Operator availability (night mode): the operator is asleep until "
        f"{local:%H:%M} {mode.timezone} ({until:%Y-%m-%d %H:%M} UTC) and cannot "
        "answer questions, approvals or requests until then. Night mode is "
        "not a reason to pause, stop or slow any work: keep goals and checks "
        "running as usual. Do not wait on them or ask them to act now: "
        "continue work that does not need them, "
        "make reversible choices within the mandate and record why, leave "
        "operator-only decisions pending, and collect open questions for one "
        "morning summary."
    )
    if mode.instructions:
        note += (
            "\nThe operator's own instructions for while they sleep:\n"
            + mode.instructions
        )
    return note


async def night_note(store: NebulaStore) -> str:
    """The per-turn availability note for Butler; empty while awake."""

    return night_note_for(await read_night_mode(store))


async def alerts_held(store: NebulaStore) -> bool:
    mode = await read_night_mode(store)
    return bool(mode and mode.hold_alerts and night_status(mode)["asleep"])
