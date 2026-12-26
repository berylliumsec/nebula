"""Butler night mode: Butler knows the operator is asleep; work keeps running."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.butler_night_mode import (
    NIGHT_MODE_ID,
    night_note,
    night_note_for,
    night_status,
)
from nebula.v3.domain import ButlerNightMode
from nebula.v3.settings_assistant_api import _GLOBAL_SETTINGS
from nebula.v3.storage import NebulaStore

HEADERS = {"Authorization": "Bearer fixture-token"}


def _mode(**changes) -> ButlerNightMode:
    values = {
        "schedule_enabled": True,
        "start": "23:00",
        "end": "07:00",
        "timezone": "America/New_York",
    }
    values.update(changes)
    return ButlerNightMode(id=NIGHT_MODE_ID, **values)


def test_schedule_crosses_midnight_in_the_operator_time_zone():
    mode = _mode()
    # 05:00 UTC = 00:00 New York (December, UTC-5): asleep until 07:00 local.
    late = night_status(mode, datetime(2026, 12, 21, 5, 0, tzinfo=UTC))
    assert late["asleep"] and late["source"] == "schedule"
    assert late["until"] == datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    # 17:00 UTC = 12:00 New York: awake, next night starts 23:00 local.
    noon = night_status(mode, datetime(2026, 12, 21, 17, 0, tzinfo=UTC))
    assert not noon["asleep"]
    assert noon["next_start"] == datetime(2026, 12, 22, 4, 0, tzinfo=UTC)
    # The schedule off: never asleep by schedule.
    assert not night_status(
        _mode(schedule_enabled=False), datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    )["asleep"]


def _flips(mode: ButlerNightMode, first: datetime, hours: int) -> list[str]:
    """Each change of asleep, in local time, checking every minute's promise."""
    zone = ZoneInfo(mode.timezone)
    flips: list[str] = []
    asleep = None
    for minute in range(hours * 60):
        now = first + timedelta(minutes=minute)
        status = night_status(mode, now)
        assert status["until"] is None or status["until"] > now
        assert status["next_start"] is None or status["next_start"] > now
        if asleep is not None and status["asleep"] != asleep:
            flips.append(now.astimezone(zone).strftime("%d %H:%M %z"))
        asleep = status["asleep"]
    return flips


def test_a_repeated_or_skipped_hour_neither_splits_nor_doubles_a_night():
    autumn = datetime(2026, 10, 31, 16, 0, tzinfo=UTC)
    # New York repeats 01:00-02:00 on November 1.
    assert _flips(_mode(start="22:00", end="01:30"), autumn, 24) == [
        "31 22:00 -0400",
        "01 01:30 -0400",
    ]
    assert _flips(_mode(start="01:30", end="09:00"), autumn, 24) == [
        "01 01:30 -0400",
        "01 09:00 -0500",
    ]
    assert _flips(_mode(start="22:00", end="07:00"), autumn, 24) == [
        "31 22:00 -0400",
        "01 07:00 -0500",
    ]
    # It skips 02:00-03:00 on March 14.
    spring = datetime(2027, 3, 13, 17, 0, tzinfo=UTC)
    assert _flips(_mode(start="22:00", end="02:30"), spring, 24) == [
        "13 22:00 -0500",
        "14 03:00 -0400",
    ]
    assert _flips(_mode(start="02:10", end="02:50"), spring, 24) == []


def test_manual_choice_overrides_the_schedule_until_it_expires():
    now = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    awake = _mode(manual="awake", manual_until=datetime(2026, 12, 21, 12, 0, tzinfo=UTC))
    assert not night_status(awake, now)["asleep"]
    # After the manual choice expires, the schedule decides again.
    expired = _mode(manual="asleep", manual_until=datetime(2026, 12, 20, 12, 0, tzinfo=UTC))
    assert night_status(expired, datetime(2026, 12, 21, 17, 0, tzinfo=UTC))["asleep"] is False


def test_note_keeps_work_running_and_carries_night_instructions():
    mode = _mode(instructions="Keep high-priority goals moving.")
    note = night_note_for(mode, datetime(2026, 12, 21, 5, 0, tzinfo=UTC))
    assert "asleep until 07:00 America/New_York" in note
    assert "not a reason to pause, stop or slow any work" in note
    assert "morning summary" in note
    assert note.endswith("Keep high-priority goals moving.")
    assert night_note_for(mode, datetime(2026, 12, 21, 17, 0, tzinfo=UTC)) == ""
    assert night_note_for(None) == ""


async def test_operator_saves_sleeps_and_wakes_through_core(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    app = create_app(store, auth_token="fixture-token", execution_data_root=tmp_path)
    async with TestClient(app) as client:
        assert (await client.get("/api/v1/butler/night-mode")).status_code == 401
        initial = (await client.get("/api/v1/butler/night-mode", headers=HEADERS)).json()
        assert initial["revision"] == 0 and initial["status"]["asleep"] is False
        body = {
            "schedule_enabled": False,
            "start": "22:30",
            "end": "06:30",
            "timezone": "Europe/London",
            "hold_alerts": False,
            "instructions": "  Don't start new projects.  ",
            "expected_revision": 0,
        }
        saved = await client.put("/api/v1/butler/night-mode", json=body, headers=HEADERS)
        assert saved.status_code == 200, saved.text
        assert saved.json()["instructions"] == "Don't start new projects."
        assert saved.json()["timezone"] == "Europe/London"
        stale = await client.put("/api/v1/butler/night-mode", json=body, headers=HEADERS)
        assert stale.status_code == 409
        bad = await client.put(
            "/api/v1/butler/night-mode",
            json={**body, "timezone": "Mars/Olympus", "expected_revision": 1},
            headers=HEADERS,
        )
        assert bad.status_code == 422
        same = await client.put(
            "/api/v1/butler/night-mode",
            json={**body, "end": "22:30", "expected_revision": 1},
            headers=HEADERS,
        )
        assert same.status_code == 422

        asleep = await client.post(
            "/api/v1/butler/night-mode/toggle", json={"state": "asleep"}, headers=HEADERS
        )
        status = asleep.json()["status"]
        assert status["asleep"] and status["source"] == "manual" and status["until"]
        assert "Don't start new projects." in await night_note(store)

        awake = await client.post(
            "/api/v1/butler/night-mode/toggle", json={"state": "awake"}, headers=HEADERS
        )
        assert awake.json()["status"]["asleep"] is False
        assert await night_note(store) == ""


def test_butler_settings_gateway_reaches_night_mode():
    assert _GLOBAL_SETTINGS.fullmatch("/api/v1/butler/night-mode")
    assert _GLOBAL_SETTINGS.fullmatch("/api/v1/butler/night-mode/toggle")


async def test_provider_butler_turn_is_told_the_operator_sleeps(tmp_path, monkeypatch):
    import json

    import nebula.v3.chat as chat_module
    from nebula.v3.artifacts import ArtifactStore
    from nebula.v3.butler_night_mode import set_asleep
    from nebula.v3.domain import Engagement, ProviderProfile
    from nebula.v3.runtime_platform import RuntimePlatform
    from tests.v3.test_butler_memory import ResponseProvider

    store = NebulaStore(tmp_path / "core.sqlite3")
    project = await store.create(Engagement(name="Project A"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
            capability_verifications={"model-a": {"model": "model-a", "status": "verified"}},
            metadata={
                "model_descriptors": [
                    {"id": "model-a", "context_window": 1_000_000, "max_output_tokens": 32_000}
                ]
            },
        )
    )
    provider = ResponseProvider(profile.id)
    monkeypatch.setattr(chat_module, "provider_from_profile", lambda _: provider)
    artifacts = ArtifactStore(tmp_path / "artifacts")
    runtime = RuntimePlatform(store=store, artifact_store=artifacts, data_root=tmp_path / "runtime")
    client = TestClient(
        create_app(store, auth_token="fixture-token", artifact_store=artifacts, tool_platform=runtime)
    )

    async def ask():
        response = await client.post(
            "/api/v1/chat/completions",
            headers=HEADERS,
            json={
                "engagement_id": project.id,
                "provider_id": profile.id,
                "model": "model-a",
                "control_assistant": True,
                "messages": [{"role": "user", "content": "Status?"}],
            },
        )
        assert response.status_code == 200, response.text
        return provider.requests[-1]

    awake = await ask()
    await set_asleep(store, "asleep")
    asleep = await ask()
    marker = "Operator availability (night mode)"
    assert marker not in json.dumps([m.model_dump(mode="json") for m in awake.messages])
    assert marker in json.dumps([m.model_dump(mode="json") for m in asleep.messages])
    # On the message, not in the instructions: the prompt cache holds.
    assert marker not in asleep.instructions
    assert asleep.instructions == awake.instructions


async def test_harness_butler_turn_is_told_the_operator_sleeps(tmp_path):
    import json

    from nebula.v3.butler_night_mode import set_asleep
    from tests.v3.test_harnesses import _runtime

    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    await set_asleep(store, "asleep")
    _, _, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="Status?",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        control_assistant=True,
    )
    marker = "Operator availability (night mode)"
    assert marker in turn.prompt
    assert marker not in json.dumps(turn.metadata["standing_instructions"])
    await runtime.shutdown()


@pytest.mark.parametrize("state", ["asleep", "awake"])
@pytest.mark.parametrize(
    ("clock", "zone", "at", "until"),
    [
        # 23:30 New York: an earlier or later wake time, and a zone change.
        ("05:00", "America/New_York", (4, 30), datetime(2026, 12, 21, 10, tzinfo=UTC)),
        ("08:00", "America/New_York", (4, 30), datetime(2026, 12, 21, 13, tzinfo=UTC)),
        ("07:00", "Europe/London", (4, 30), datetime(2026, 12, 21, 7, tzinfo=UTC)),
        # 06:30: the new wake time has passed, so the night is over.
        ("06:00", "America/New_York", (11, 30), None),
    ],
)
async def test_a_new_wake_time_moves_the_manual_choice(
    tmp_path, monkeypatch, state, clock, zone, at, until
):
    import nebula.v3.butler_night_mode as night

    now = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)
    monkeypatch.setattr(night, "utc_now", lambda: now)
    store = NebulaStore(tmp_path / "core.db")
    body = {
        "schedule_enabled": True,
        "start": "23:00",
        "end": "07:00",
        "timezone": "America/New_York",
        "hold_alerts": True,
    }
    first = night.NightModeUpdate(**body, expected_revision=0)
    await night.save_night_mode(store, first)
    current = await night.set_asleep(store, state)
    now = datetime(2026, 12, 21, *at, tzinfo=UTC)
    await night.save_night_mode(
        store,
        night.NightModeUpdate(
            **{**body, "end": clock, "timezone": zone},
            expected_revision=current["revision"],
        ),
    )
    mode = await night.read_night_mode(store)
    assert mode is not None
    assert (mode.manual, mode.manual_until) == (state if until else None, until)
    if until is None:
        assert not night_status(mode, now)["asleep"]
