"""Deployment status and the activity read show what the state auditor proved.

The process row said ``ready`` (and ``ready_verified``) while the worker's own
project execution was still ``prepared``. Status now reports the worker's live
execution state and reason next to the process row, and a working turn the
auditor could not prove is reported as not confirmed.
"""

import pytest

from nebula.v3.domain import ChatSession, ChatTurn, ChatTurnStatus
from nebula.v3.state_auditor import StateAuditor, unconfirmed_turns
from tests.v3.test_deployment_lifecycle import host as host
from tests.v3.test_deployment_lifecycle import worker
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_status_reports_live_execution_beside_the_process_row(host):
    coordinator, store = host
    stuck = await worker(host, "v1")
    blocked = await worker(host, "v1")
    await coordinator.coordination.claim_project("one", stuck)
    await coordinator.coordination.claim_project("two", blocked)
    await store.create(
        ChatSession(
            id="chat",
            engagement_id="one",
            title="Synthetic chat",
            model="synthetic-model",
            provider_profile_id="synthetic-provider",
        )
    )
    await store.create(
        ChatTurn(
            id="silent",
            engagement_id="one",
            session_id="chat",
            model="synthetic-model",
            provider_profile_id="synthetic-provider",
            status=ChatTurnStatus.ROUTING,
        )
    )
    answers = {
        stuck: {"state": "prepared", "activation_started": True},
        # A worker with recovery blockers may legitimately stay prepared.
        blocked: {"state": "prepared", "recovery_blockers": ["Synthetic blocker"]},
    }

    async def worker_status(identity, _timeout):
        return answers[identity]

    auditor = StateAuditor(
        coordinator.database, worker_status=worker_status, grace_seconds=0
    )
    await auditor.run_pass()

    processes = {row.runtime_id: row for row in (await coordinator.status()).processes}
    assert processes[stuck].ready_verified is True
    assert processes[stuck].execution_state == "prepared"
    assert processes[stuck].execution_verified is False
    assert "still prepared" in processes[stuck].execution_reason
    # The worker itself and its routing turn without a stream are unproven.
    assert processes[stuck].unproven_claims == 2
    assert processes[stuck].execution_observed_at_ms is not None
    assert processes[blocked].execution_state == "prepared"
    assert processes[blocked].execution_verified is True
    assert processes[blocked].unproven_claims == 0

    async with coordinator.database.session() as session:
        unconfirmed = await unconfirmed_turns(session, "one", ["silent", "absent"])
    assert list(unconfirmed) == ["silent"]
