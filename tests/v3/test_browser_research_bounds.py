"""Browser research, search-disclosure and mission-planning edge cases."""

import asyncio
import random
import time

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from nebula.v3.agent_tooling import ToolMissionSupervisor, role_for_tool
from nebula.v3.browser_automation import _safe_json
from nebula.v3.browser_research import (
    BrowserResearchService,
    CompareRequest,
    HarImportRequest,
    InterceptCreateRequest,
    InterceptDecisionRequest,
    RepeaterResultRequest,
)
from nebula.v3.browser_security import BrowserSecurityService, BrowserWorkflowError
from nebula.v3.browser_tools import autonomous_browser_specs
from nebula.v3.domain import (
    AgentRun,
    BrowserIdentity,
    BrowserRepeaterResult,
    BrowserRepeaterTab,
    BrowserSession,
    BrowserTabState,
    Engagement,
    RunBudget,
    ScopePolicy,
    Task,
)
from nebula.v3.orchestration import MissionRuntime, SpecialistResult
from nebula.v3.storage import ConflictError, NebulaStore
from nebula.v3.web_search import scope_disclosure_conflict
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

pytestmark = pytest.mark.anyio


async def _browser(tmp_path, **options):
    store = NebulaStore(tmp_path / "browser.db")
    project = await store.create(Engagement(name="Synthetic"))
    scope = await store.create(
        ScopePolicy(
            engagement_id=project.id, allowed_domains=["h.test"], allowed_ports=[443]
        )
    )
    await store.update(Engagement, project.id, {"scope_policy_id": scope.id})
    identity = await store.create(BrowserIdentity(engagement_id=project.id, name="i"))
    session = await store.create(
        BrowserSession(
            engagement_id=project.id,
            name="s",
            identity_id=identity.id,
            tabs=[BrowserTabState(id="t")],
            active_tab_id="t",
            **options,
        )
    )
    research = BrowserResearchService(store, BrowserSecurityService(store))
    return store, scope, session, research


async def test_compare_scores_near_equal_text_and_leaves_core_responsive():
    research = BrowserResearchService(None, None)
    source = random.Random(1)
    body = "".join(source.choice("0123456789abcdef") for _ in range(70_000))
    shuffled = "".join(source.sample(body, len(body)))
    near = await research.compare(CompareRequest(left="x" + body, right=body))
    assert near["similarity"] > 0.99 and near["similarity_exact"]

    longest = 0.0

    async def heartbeat():
        nonlocal longest
        while True:
            before = time.monotonic()
            await asyncio.sleep(0.01)
            longest = max(longest, time.monotonic() - before)

    beat = asyncio.create_task(heartbeat())
    started = time.monotonic()
    different = await research.compare(CompareRequest(left=shuffled, right=body))
    elapsed = time.monotonic() - started
    beat.cancel()
    assert 0 < different["similarity"] < 0.9
    assert elapsed < 10 and longest < 1


async def test_compare_reports_a_bounded_similarity_as_a_lower_bound():
    source = random.Random(2)
    body = "".join(source.choice("0123456789abcdef") for _ in range(400_000))
    edited = body[:100_000] + "ZZ" + body[100_000:300_000] + body[300_100:]
    edited = "start" + edited + "end"
    result = await BrowserResearchService(None, None).compare(
        CompareRequest(left=edited, right=body)
    )
    assert result["similarity"] > 0.999


async def test_stale_repeater_result_saves_nothing(tmp_path):
    store, _, session, research = await _browser(tmp_path)
    tab = await store.create(
        BrowserRepeaterTab(
            engagement_id=session.engagement_id,
            session_id=session.id,
            identity_id=session.identity_id,
            name="r",
            method="GET",
            url="https://h.test/",
            state="running",
        )
    )
    stale = RepeaterResultRequest(
        expected_revision=tab.revision + 1, status_code=200, actor_id="operator"
    )
    with pytest.raises(ConflictError):
        await research.record_repeater_result(tab.id, stale)
    assert await store.find_entities(BrowserRepeaterResult, {"tab_id": tab.id}) == []

    current = stale.model_copy(update={"expected_revision": tab.revision})
    saved = await research.record_repeater_result(tab.id, current)
    updated = await store.get(BrowserRepeaterTab, tab.id)
    assert (updated.state, updated.request_count) == ("ready", 1)
    assert updated.history_exchange_ids == [saved.id]
    events = await store.replay_operation_events(tab.id)
    assert [item.event_type for item in events] == [
        "browser_repeater_tab.result_recorded"
    ]


async def test_har_entry_without_a_response_does_not_stop_the_import(tmp_path):
    _, _, session, research = await _browser(tmp_path)
    entries = [
        {"request": {"url": "https://h.test/a"}, "response": {"status": 200}},
        {"request": {"url": "https://h.test/b"}, "response": None},
        {"request": {"url": "https://h.test/c"}, "response": {"headers": ["bad"]}},
        {"request": {"url": "https://h.test/d"}, "response": {"headers": None}},
    ]
    result = await research.import_har(
        session.engagement_id,
        HarImportRequest(session_id=session.id, har={"log": {"entries": entries}}),
        "operator",
    )
    assert (result["imported"], result["skipped"]) == (3, 1)


async def test_paused_intercept_can_be_dropped_after_its_target_left_scope(tmp_path):
    store, scope, session, research = await _browser(
        tmp_path, runtime_kind="agent_security", interception_enabled=True
    )
    item = await research.pause_intercept(
        session.id,
        InterceptCreateRequest(
            tab_id="t",
            transaction_id="1:request",
            phase="request",
            method="GET",
            url="https://h.test/",
        ),
        "proxy",
    )
    await store.update(ScopePolicy, scope.id, {"allowed_domains": ["other.test"]})

    def decision(value):
        return InterceptDecisionRequest(
            expected_revision=item.revision, decision=value, operator_id="operator"
        )

    with pytest.raises(BrowserWorkflowError):
        await research.decide_intercept(item.id, decision("forward"))
    dropped = await research.decide_intercept(item.id, decision("drop"))
    assert dropped.state == "dropped"


def test_accepted_command_arguments_are_kept_whole_or_marked():
    arguments = {"body": "a" * 20_000, "items": list(range(300)), "password": "x"}
    kept = _safe_json(arguments, limit=32_000)
    assert kept == {**arguments, "password": "<redacted>"}
    assert _safe_json({"body": "a" * 40_000}, limit=32_000)["truncated"] is True


@pytest.mark.parametrize(
    ("query", "disclosed"),
    [
        ("exploit 2001:db8::15", "2001:db8::15"),
        ("http://[2001:db8::15]:80/ error", "2001:db8::15"),
        ("why is 2001:0DB8:0:0::15: down", "2001:0db8:0:0::15"),
        ("host ::ffff:192.0.2.9 banner", "::ffff:192.0.2.9"),
        ("192.0.2.9:8080 banner", "192.0.2.9"),
        ("fe80:: and 2001:db8::16", None),
        ("regex [ escape at 12:30", None),
    ],
)
def test_scoped_url_address_is_never_sent_to_search_engines(query, disclosed):
    scope = ScopePolicy(
        engagement_id="e",
        allowed_urls=["http://[2001:db8::15]/", "http://192.0.2.9/admin"],
        allowed_ports=[80],
    )
    assert scope_disclosure_conflict(query, scope) == disclosed


class _Died(BaseException):
    """The process is gone; nothing after the write runs."""


@pytest.mark.parametrize("saved", [True, False])
async def test_mission_recovers_from_a_crash_while_its_plan_is_saved(
    tmp_path, monkeypatch, saved
):
    store = NebulaStore(tmp_path / "plan.db")
    project = await store.create(Engagement(name="Synthetic"))
    specs = autonomous_browser_specs()
    role = role_for_tool("target.observe", specs["target.observe"])

    class Specialist:
        async def execute(self, *_args, **_kwargs):
            return SpecialistResult(summary="ok")

    Specialist.role = role
    runtime = MissionRuntime(
        store=store,
        checkpointer=InMemorySaver(),
        supervisor=ToolMissionSupervisor(specs),
        specialists={role: Specialist()},
    )
    run = await store.create(AgentRun(engagement_id=project.id, objective="o"))
    with monkeypatch.context() as patch:
        # Old code announced the plan through update_with_event.
        for name in ("update_with_event", "revise_run_with_event"):
            real = getattr(store, name)

            async def dies(*args, _real=real, **kwargs):
                planned = kwargs.get("event_type") == "run.planned"
                if planned and not saved:
                    raise _Died
                result = await _real(*args, **kwargs)
                if planned:
                    raise _Died
                return result

            patch.setattr(store, name, dies)
        with pytest.raises(_Died):
            await runtime.start(
                run_id=run.id,
                engagement_id=project.id,
                objective="o",
                budget=RunBudget(),
                context={"tool_names": ["target.observe"]},
            )
    await runtime.recover(run.id)
    planned = [
        event
        for event in await store.replay_events(run.id)
        if event.event_type == "run.planned"
    ]
    tasks = await store.list_entities(Task)
    assert [task.id for task in tasks] == [t["id"] for t in planned[0].payload["tasks"]]
    assert len(planned) == 1
