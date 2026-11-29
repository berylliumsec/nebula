"""Butler can read a harness's quota by profile name, not only by ID.

Butler's mandate names harness profiles by name, so nebula.work.harness_quota
failed as "unavailable" every time it was called with a name.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nebula.v3.control_assistant_work import ControlAssistantWork
from nebula.v3.domain import HarnessKind, HarnessProfile
from nebula.v3.storage import NotFoundError
from nebula.v3.tools import GuidedToolError

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _profile(profile_id: str, name: str, *, enabled: bool = True) -> HarnessProfile:
    return HarnessProfile(
        id=profile_id, name=name, kind=HarnessKind.CLAUDE_AGENT_SDK, enabled=enabled
    )


class _Store:
    def __init__(self, profiles: list[HarnessProfile]) -> None:
        self.profiles = {item.id: item for item in profiles}

    async def get(self, kind, entity_id):
        if entity_id not in self.profiles:
            raise NotFoundError(f"harnesses entity not found: {entity_id}")
        return self.profiles[entity_id]

    async def find_entities(self, kind, filters, limit=None):
        return list(self.profiles.values())


def _work(profiles: list[HarnessProfile]) -> ControlAssistantWork:
    work = ControlAssistantWork.__new__(ControlAssistantWork)
    work.store = _Store(profiles)  # type: ignore[assignment]
    work.quota_observer = None  # type: ignore[assignment]

    async def _project(project_id):
        return SimpleNamespace(id=project_id)

    work._project = _project  # type: ignore[method-assign]
    return work


async def test_a_unique_profile_name_reads_that_profiles_quota():
    work = _work([_profile("459c3a40", "claude-business-personal"), _profile("6b67e098", "Claude")])
    by_id = await work.harness_quota("p1", {"profile_id": "6b67e098"})
    assert by_id["profile_id"] == "6b67e098"
    by_name = await work.harness_quota("p1", {"profile_id": "CLAUDE"})
    assert by_name["profile_id"] == "6b67e098"


async def test_an_unknown_or_shared_name_lists_the_enabled_profile_ids():
    work = _work(
        [
            _profile("a1", "Claude"),
            _profile("a2", "Claude"),
            _profile("b1", "Off", enabled=False),
        ]
    )
    with pytest.raises(GuidedToolError) as shared:
        await work.harness_quota("p1", {"profile_id": "claude"})
    assert "share that name" in shared.value.problem
    with pytest.raises(GuidedToolError) as unknown:
        await work.harness_quota("p1", {"profile_id": "nope"})
    assert "a1 (Claude" in unknown.value.next_action
    assert "b1" not in unknown.value.next_action
    assert getattr(unknown.value, "_nebula_before_execution", False) is True
