"""Provider turns default to low effort; an effort Butler chooses survives routing."""

import anyio
import pytest

from nebula.v3 import goal_runtime_routing as routing
from nebula.v3.chat_assistant_config import (
    ChatAssistantConfigPatch,
    update_chat_assistant_config,
)
from nebula.v3.domain import ChatSession
from nebula.v3.storage import RevisionConflict
from nebula.v3.providers import (
    ProviderConfig,
    ProviderFlavor,
    ProviderKind,
    default_reasoning_effort,
)
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_provider_tools_context import _service

DEEPSEEK = "deepseek/deepseek-v4.1-flash-1017"


def _config(**values):
    return ProviderConfig(
        id="p",
        kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://openrouter.ai/api/v1",
        **values,
    )


def test_unset_effort_is_low_only_where_the_model_offers_it():
    assert default_reasoning_effort(_config(), DEEPSEEK) == "low"
    assert (
        default_reasoning_effort(
            _config(model_reasoning_efforts={"m": ["low", "high"]}), "m"
        )
        == "low"
    )
    assert (
        default_reasoning_effort(_config(model_reasoning_efforts={"m": ["high"]}), "m")
        is None
    )
    assert default_reasoning_effort(_config(), "unknown/model") is None
    assert (
        default_reasoning_effort(
            _config(flavor=ProviderFlavor.DEEPSEEK), "deepseek-chat"
        )
        == "low"
    )


def _route(effort="low"):
    return routing.Route.model_validate(
        {
            "name": "bulk",
            "main": {
                "backend": "provider",
                "provider_id": "p",
                "model": DEEPSEEK,
                "reasoning_effort": effort,
            },
        }
    )


def test_strict_routing_keeps_an_effort_butler_pinned():
    signature = {"backend": "provider", "profile_id": "p", "model": DEEPSEEK}
    chosen = {"reasoning_effort": "high"}
    assert not routing.matches_route(signature, _route(), chosen, strict=True)
    assert "reasoning_effort" in routing.route_patch(_route(), chosen).model_fields_set
    pinned = {**chosen, routing.PINNED_EFFORT_KEY: True}
    assert routing.matches_route(signature, _route(), pinned, strict=True)
    assert (
        "reasoning_effort" not in routing.route_patch(_route(), pinned).model_fields_set
    )


@pytest.mark.anyio
async def test_butler_effort_choice_is_pinned_and_clearing_unpins(
    tmp_path, monkeypatch
):
    service, request, _ = await _service(tmp_path, monkeypatch)
    first = await service.prepare_async(request)
    await service.complete(first)

    async def save(effort, pin):
        # Turn bookkeeping may still bump the chat's revision; re-read it.
        for _ in range(20):
            session = await service.store.get(ChatSession, first.session.id)
            try:
                return await update_chat_assistant_config(
                    service.store,
                    session,
                    ChatAssistantConfigPatch(reasoning_effort=effort),
                    expected_revision=session.revision,
                    pin_reasoning_effort=pin,
                )
            except RevisionConflict:
                await anyio.sleep(0.05)
        raise AssertionError("chat revision never settled")

    assert "reasoning_effort_pinned" not in (await save("high", False)).metadata
    assert (await save("high", True)).metadata["reasoning_effort_pinned"] is True
    assert "reasoning_effort_pinned" not in (await save(None, True)).metadata
