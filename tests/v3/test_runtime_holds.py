from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.domain import (
    HarnessCapabilities,
    HarnessKind,
    HarnessProfile,
    ProviderProfile,
)
from nebula.v3.runtime_holds import routable, unavailable_detail
from nebula.v3.settings_assistant_tools import model_choices
from nebula.v3.storage import NebulaStore

AUTH = {"Authorization": "Bearer test-token"}


async def test_held_runtimes_are_skipped_refused_and_released(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    provider = await store.create(
        ProviderProfile(
            name="Local model",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["small"],
        )
    )
    harness = await store.create(
        HarnessProfile(
            name="Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/usr/bin/true",
            capabilities=HarnessCapabilities(models=["model-a"]),
        )
    )
    client = TestClient(create_app(store, auth_token="test-token"))

    placed = await client.post(
        f"/api/v1/providers/{provider.id}/hold",
        json={"reason": "vendor incident"},
        headers=AUTH,
    )
    assert placed.status_code == 200, placed.text
    assert placed.json()["hold"]["reason"] == "vendor incident"
    assert placed.json()["enabled"] is True
    harness_hold = await client.post(
        f"/api/v1/harnesses/{harness.id}/hold", headers=AUTH
    )
    assert harness_hold.status_code == 200, harness_hold.text
    assert harness_hold.json()["hold"]["placed_at"]

    # Automatic choices skip held runtimes; pinned selections are refused.
    assert await model_choices(store) == {"providers": [], "harnesses": []}
    held_provider = await store.get(ProviderProfile, provider.id)
    assert not routable(held_provider)
    assert "on hold: vendor incident" in unavailable_detail(held_provider)

    released = await client.delete(
        f"/api/v1/providers/{provider.id}/hold", headers=AUTH
    )
    assert released.status_code == 200, released.text
    assert released.json()["hold"] is None
    choices = await model_choices(store)
    assert [item["id"] for item in choices["providers"]] == [provider.id]
    assert choices["harnesses"] == []
