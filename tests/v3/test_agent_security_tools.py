import asyncio
import base64

import httpx
import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from types import SimpleNamespace

from jsonschema import Draft202012Validator

from nebula.v3.agent_security_tools import (
    SecurityToolsRuntime,
    PROFILE_ID,
    PROFILE_NAME,
)
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.browserd import BrowserdSecurityResponse
from nebula.v3.browser_security import (
    BrowserSecurityService,
    BrowserTrafficRecordRequest,
)
from nebula.v3.domain import (
    Artifact,
    BrowserCrawlJob,
    BrowserIdentity,
    BrowserRepeaterResult,
    BrowserSession,
    BrowserSessionStatus,
    BrowserTabState,
    Engagement,
    Evidence,
    Finding,
    McpServerProfile,
    McpTransport,
    ScopePolicy,
)
from nebula.v3.storage import NebulaStore


class StubSessions:
    def __init__(self, session):
        self.session = session
        self.requests = []
        self.stopped = []

    async def ensure(self, project_id):
        assert project_id == self.session.engagement_id
        return self.session

    async def request(self, project_id, request):
        assert project_id == self.session.engagement_id
        assert request.identity_id == self.session.identity_id
        self.requests.append(request)
        return BrowserdSecurityResponse(
            url=request.url,
            status_code=200,
            headers={"content-type": "text/plain"},
            body_base64="b2s=",
            body_bytes=2,
            truncated=False,
        )

    async def stop(self, project_id, *, reason):
        self.stopped.append((project_id, reason))
        return 1


async def _project(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project = await store.create(Engagement(name="Security tools"))
    scope = await store.create(
        ScopePolicy(
            engagement_id=project.id,
            allowed_domains=["example.test"],
            allowed_ports=[443],
        )
    )
    (await store.update(Engagement, project.id, {"scope_policy_id": scope.id}))
    identity = await store.create(
        BrowserIdentity(
            engagement_id=project.id,
            name="Headless",
            metadata={"runtime_kind": "agent_security"},
        )
    )
    session = await store.create(
        BrowserSession(
            engagement_id=project.id,
            identity_id=identity.id,
            runtime_kind="agent_security",
            name="Headless",
            tabs=[BrowserTabState(id="headless-tab")],
            active_tab_id="headless-tab",
        )
    )
    return store, project, session


async def test_security_tools_profile_is_optional_and_schemas_are_valid(tmp_path):
    store, _, session = await _project(tmp_path)
    runtime = SecurityToolsRuntime(store, StubSessions(session))
    profile = await runtime.register_profile()
    assert profile.id == PROFILE_ID
    assert profile.name == PROFILE_NAME
    assert profile.transport == McpTransport.BUILTIN
    assert profile.enabled is True
    assert profile.required is False
    assert (
        await store.get(McpServerProfile, PROFILE_ID)
    ).capabilities.checked_at is not None
    for tool in profile.capabilities.tools:
        Draft202012Validator.check_schema(tool.input_schema)
        assert tool.open_world is False
    assert (await runtime.register_profile()).id == PROFILE_ID
    (
        await store.update(
            McpServerProfile,
            PROFILE_ID,
            {
                "name": "security-tools",
                "capabilities": {"protocol_version": "2025-06-18", "tools": []},
            },
            expected_revision=profile.revision,
        )
    )
    refreshed = await runtime.register_profile()
    assert refreshed.name == PROFILE_NAME
    assert {item.name for item in refreshed.capabilities.tools} >= {
        "traffic",
        "har_export",
        "token_analysis",
        "evidence_from_exchange",
        "finding_candidate",
    }


async def test_headless_status_explains_a_failed_start(tmp_path):
    store, project, session = await _project(tmp_path)
    paused = await store.update(
        BrowserSession,
        session.id,
        {
            "status": BrowserSessionStatus.PAUSED.value,
            "metadata": {"last_start_error": "Chromium could not launch"},
        },
        expected_revision=session.revision,
    )
    assert paused.status == BrowserSessionStatus.PAUSED
    result = await SecurityToolsRuntime(store, StubSessions(paused)).call_tool(
        project.id, "status", {}
    )
    assert result["structuredContent"]["state"] == "paused"
    assert (
        result["structuredContent"]["last_start_error"] == "Chromium could not launch"
    )


async def test_repeater_uses_headless_identity_and_saves_durable_result(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NEBULA_ONE_BROWSER_CUTOVER", "1")
    store, project, session = await _project(tmp_path)
    sessions = StubSessions(session)
    artifacts = ArtifactStore(tmp_path / "artifacts")
    sessions.host = SimpleNamespace(artifact_store=artifacts)
    runtime = SecurityToolsRuntime(store, sessions)

    async def run():
        capture = await runtime.call_tool(project.id, "capture", {"mode": "bodies"})
        assert capture["structuredContent"]["capture_mode"] == "bodies"
        sessions.session = await store.get(BrowserSession, session.id)
        result = await runtime.call_tool(
            project.id,
            "repeater",
            {
                "method": "GET",
                "url": "https://example.test/path",
            },
        )
        assert result["structuredContent"]["status_code"] == 200
        assert len(sessions.requests) == 1
        assert sessions.requests[0].url == "https://example.test/path"
        saved = await store.get(
            BrowserRepeaterResult, result["structuredContent"]["result_id"]
        )
        assert saved.engagement_id == project.id
        assert saved.status_code == 200
        assert saved.response_body_artifact_id
        artifact = await store.get(Artifact, saved.response_body_artifact_id)
        assert artifacts.read(artifact) == b"ok"
        exchange = await BrowserSecurityService(store).record_traffic(
            session.id,
            BrowserTrafficRecordRequest(
                tab_id="headless-tab",
                method="GET",
                url="https://example.test/path",
                status_code=200,
                response_headers={"content-type": "text/plain"},
            ),
            "test-proxy",
        )
        traffic = await runtime.call_tool(project.id, "traffic", {"limit": 5})
        assert [item["id"] for item in traffic["structuredContent"]["exchanges"]] == [
            exchange.id
        ]
        har = await runtime.call_tool(project.id, "har_export", {"limit": 5})
        assert (
            har["structuredContent"]["har"]["log"]["entries"][0]["request"]["url"]
            == exchange.url
        )
        analysis = await runtime.call_tool(
            project.id,
            "token_analysis",
            {
                "samples": ["abc", "abd"],
                "source_exchange_ids": [exchange.id],
            },
        )
        assert analysis["structuredContent"]["sample_count"] == 2
        evidence = await runtime.call_tool(
            project.id,
            "evidence_from_exchange",
            {
                "exchange_id": exchange.id,
                "title": "Scoped response",
            },
        )
        evidence_id = evidence["structuredContent"]["evidence_id"]
        assert (await store.get(Evidence, evidence_id)).metadata[
            "browser_exchange_id"
        ] == exchange.id
        finding = await runtime.call_tool(
            project.id,
            "finding_candidate",
            {
                "title": "Review this response",
                "evidence_ids": [evidence_id],
                "source_exchange_ids": [exchange.id],
            },
        )
        assert (
            await store.get(Finding, finding["structuredContent"]["finding_id"])
        ).status.value == "candidate"
        await runtime.close()

    (await run())


async def test_interception_control_and_project_stop_are_separate_from_visible_browser(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NEBULA_ONE_BROWSER_CUTOVER", "1")
    store, project, session = await _project(tmp_path)
    sessions = StubSessions(session)
    runtime = SecurityToolsRuntime(store, sessions)

    async def run():
        enabled = await runtime.call_tool(project.id, "intercept", {"enabled": True})
        assert enabled["structuredContent"]["enabled"] is True
        assert (
            await store.get(BrowserSession, session.id)
        ).interception_enabled is True
        status = await runtime.call_tool(project.id, "status", {})
        assert status["structuredContent"]["interception_enabled"] is True
        stopped = await runtime.call_tool(project.id, "stop", {})
        assert stopped["structuredContent"]["stopped_sessions"] == 1
        assert sessions.stopped[0][0] == project.id
        await runtime.close()

    (await run())


pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("start_answers", [True, False])
async def test_crawl_passes_anchors_and_links_that_do_not_answer(
    tmp_path, start_answers
):
    store, project, session = await _project(tmp_path)
    start = "https://example.test/#top"
    dead = "https://example.test/dead"
    page = (
        b'<a href="data:x">d</a><a href="/'
        + b"a" * 17_000
        + b'">l</a><a href="http://[domain]/x">y</a><a href="#main">Skip</a><a href="/dead#x">x</a><a href="/two">2</a>'
    )

    class Sessions(StubSessions):
        asked: list[str] = []

        async def request(self, _project_id, request):
            self.asked.append(request.url)
            if request.url == dead or not start_answers:
                response = httpx.Response(
                    500, request=httpx.Request("POST", "http://browserd.test/")
                )
                response.raise_for_status()
            return BrowserdSecurityResponse(
                url=request.url,
                status_code=200,
                headers={"content-type": "text/html"},
                body_base64=base64.b64encode(page).decode(),
                body_bytes=len(page),
                truncated=False,
            )

    sessions = Sessions(session)
    sessions.asked = []
    runtime = SecurityToolsRuntime(store, sessions)
    result = await runtime.call_tool(
        project.id, "crawl", {"start_url": start, "max_requests": 20}
    )
    await asyncio.gather(*runtime._tasks)
    job = await store.get(BrowserCrawlJob, result["structuredContent"]["crawl_id"])
    if start_answers:
        assert job.state == "complete"
        assert "https://example.test/two" in sessions.asked
        assert not [url for url in sessions.asked if "#" in url]
        assert job.error == f"1 link(s) did not answer; first: {dead}"
    else:
        assert job.state == "failed"
        assert "start page did not answer" in job.error
