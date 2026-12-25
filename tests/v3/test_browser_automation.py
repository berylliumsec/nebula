from tests.v3.async_test_support import (
    AsyncTestClient,
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from datetime import timedelta
from pathlib import Path

import pytest

from nebula.v3.api import create_app
from nebula.v3.browser_automation import (
    BrowserAutomationRequestError,
    BrowserAutomationService,
    BrowserAutonomyRequestModel,
    BrowserCommandClaimRequest,
    BrowserCommandCreateRequest,
    BrowserCommandResultRequest,
    BrowserProxyRuleRequest,
)
from nebula.v3.browser_tools import BrowserAutomationBroker, autonomous_browser_specs
from nebula.v3.domain import (
    AgentRun,
    BrowserAutomationLease,
    BrowserAutomationLeaseStatus,
    BrowserCommand,
    BrowserCommandStatus,
    BrowserCrawlJob,
    BrowserIdentity,
    BrowserSession,
    BrowserSiteNode,
    Engagement,
    ScopePolicy,
    utc_now,
)
from nebula.v3.storage import NebulaStore
from nebula.v3.tools import ToolInvocation
from tests.v3.row_horizon_fixture import seed_older_copies


async def _project(store: NebulaStore) -> tuple[Engagement, str]:
    project = Engagement(name="Automation lab")
    (await store.create(project))
    scope = ScopePolicy(
        engagement_id=project.id,
        allowed_domains=["app.example.test"],
        allowed_ports=[443],
    )
    (await store.create(scope))
    project = await store.update(
        Engagement,
        project.id,
        {"scope_policy_id": scope.id},
        expected_revision=project.revision,
    )
    return project, scope.id


async def _run(store: NebulaStore, project: Engagement) -> AgentRun:
    run = AgentRun(engagement_id=project.id, objective="test browser application")
    return await store.create(run)


async def test_browser_automation_lease_claim_and_finish_are_durable(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, _ = await _project(store)
    run = await _run(store, project)
    service = BrowserAutomationService(store)
    session = await service.store.list_entities(
        __import__("nebula.v3.domain", fromlist=["BrowserSession"]).BrowserSession,
        engagement_id=project.id,
        limit=1,
    )
    if not session:
        identity = __import__(
            "nebula.v3.domain", fromlist=["BrowserIdentity"]
        ).BrowserIdentity(engagement_id=project.id, name="Test identity")
        (await store.create(identity))
        session_entity = __import__(
            "nebula.v3.domain", fromlist=["BrowserSession"]
        ).BrowserSession(
            engagement_id=project.id,
            name="Test session",
            identity_id=identity.id,
            device_owner="desktop-1",
        )
        (await store.create(session_entity))
    else:
        session_entity = session[0]
    request = BrowserAutonomyRequestModel(
        session_id=session_entity.id,
        targets=["https://app.example.test/"],
        credential_refs=["vault:browser-test"],
    )
    lease = await service.create_lease(run.id, project.id, request, "operator")
    command = await service.enqueue_command(
        lease.id,
        BrowserCommandCreateRequest(
            tab_id="tab-1",
            kind="browser.navigate",
            arguments={"url": "https://app.example.test/account"},
        ),
        "agent",
    )
    claimed = await service.claim_command(
        command.id, BrowserCommandClaimRequest(device_id="desktop-1")
    )
    assert claimed.status == BrowserCommandStatus.CLAIMED
    finished = await service.finish_command(
        command.id,
        BrowserCommandResultRequest(
            device_id="desktop-1",
            claim_token=claimed.claim_token or "",
            state="complete",
            result={"url": "https://app.example.test/account", "page": "untrusted"},
        ),
    )
    assert finished.status == BrowserCommandStatus.COMPLETE
    assert (await service.status(project.id, run.id)).commands[0].result[
        "page"
    ] == "untrusted"


async def test_browser_runtime_exposes_backend_neutral_research_tools(tmp_path):
    async def scenario() -> None:
        store = NebulaStore(tmp_path / "nebula.db")
        project, scope_id = await _project(store)
        run = await _run(store, project)
        service = BrowserAutomationService(store)
        from nebula.v3.domain import BrowserCrawlJob, BrowserIdentity, BrowserSession

        identity = await store.create(
            BrowserIdentity(engagement_id=project.id, name="Test identity")
        )
        session = await store.create(
            BrowserSession(
                engagement_id=project.id,
                name="Test session",
                identity_id=identity.id,
                device_owner="desktop-1",
            )
        )
        (
            await service.create_lease(
                run.id,
                project.id,
                BrowserAutonomyRequestModel(
                    session_id=session.id,
                    targets=["https://app.example.test/"],
                ),
                "operator",
            )
        )
        broker = BrowserAutomationBroker(store, service)
        scope = await store.get(ScopePolicy, scope_id)
        assert {
            "target.crawl",
            "repeater.create",
            "analysis.tokens",
        } <= set(autonomous_browser_specs())

        result = await broker.execute(
            ToolInvocation(
                engagement_id=project.id,
                run_id=run.id,
                tool_name="target.crawl",
                arguments={
                    "start_url": "https://app.example.test/docs",
                    "max_requests": 10,
                },
                workspace=Path(tmp_path),
                idempotency_key="crawl-1",
            ),
            scope,
        )
        assert result.output["status"] == "draft"
        assert (await store.count(BrowserCrawlJob)) == 1

        decoded = await broker.execute(
            ToolInvocation(
                engagement_id=project.id,
                run_id=run.id,
                tool_name="analysis.decode",
                arguments={"operation": "url_decode", "value": "a%2Fb"},
                workspace=Path(tmp_path),
                idempotency_key="decode-1",
            ),
            scope,
        )
        assert decoded.output["result"] == "a/b"

    (await scenario())


async def test_browser_automation_rejects_scope_expansion_and_secret_values(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, _ = await _project(store)
    run = await _run(store, project)
    service = BrowserAutomationService(store)
    from nebula.v3.domain import BrowserIdentity, BrowserSession

    identity = BrowserIdentity(engagement_id=project.id, name="Test identity")
    (await store.create(identity))
    session = BrowserSession(
        engagement_id=project.id,
        name="Test session",
        identity_id=identity.id,
        device_owner="desktop-1",
    )
    (await store.create(session))
    lease = await service.create_lease(
        run.id,
        project.id,
        BrowserAutonomyRequestModel(
            session_id=session.id, targets=["https://app.example.test/"]
        ),
        "operator",
    )
    with pytest.raises(BrowserAutomationRequestError, match="outside"):
        (
            await service.enqueue_command(
                lease.id,
                BrowserCommandCreateRequest(
                    tab_id="tab-1",
                    kind="browser.navigate",
                    arguments={"url": "https://outside.example/"},
                ),
                "agent",
            )
        )
    with pytest.raises(BrowserAutomationRequestError, match="credential_ref"):
        (
            await service.enqueue_command(
                lease.id,
                BrowserCommandCreateRequest(
                    tab_id="tab-1",
                    kind="browser.replay",
                    arguments={
                        "url": "https://app.example.test/",
                        "method": "POST",
                        "password": "plaintext",
                    },
                ),
                "agent",
            )
        )


async def test_proxy_rules_are_declarative_and_revoke_with_run(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, _ = await _project(store)
    run = await _run(store, project)
    service = BrowserAutomationService(store)
    from nebula.v3.domain import BrowserIdentity, BrowserSession

    identity = BrowserIdentity(engagement_id=project.id, name="Test identity")
    (await store.create(identity))
    session = BrowserSession(
        engagement_id=project.id,
        name="Test session",
        identity_id=identity.id,
        device_owner="desktop-1",
        proxy_enabled=True,
        proxy_trust_acknowledged=True,
    )
    (await store.create(session))
    lease = await service.create_lease(
        run.id,
        project.id,
        BrowserAutonomyRequestModel(
            session_id=session.id, targets=["https://app.example.test/"]
        ),
        "operator",
    )
    rule = await service.add_rule(
        lease.id,
        BrowserProxyRuleRequest(
            match={"host": "app.example.test", "path": "/api"},
            action={"type": "set_header", "name": "X-Test", "value": "1"},
        ),
        "agent",
    )
    assert rule.enabled is True
    (await service.revoke_run(run.id, "operator stop", "operator"))
    assert (await service.status(project.id, run.id)).leases[
        0
    ].status.value == "revoked"
    assert (await service.status(project.id, run.id)).rules[0].enabled is False
    assert (await store.get(type(session), session.id)).proxy_enabled is False


async def test_a_run_cannot_remove_another_leases_proxy_rule(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, run, service, lease, scope = await _leased_service(store, tmp_path)
    rule = await service.add_rule(
        lease.id,
        BrowserProxyRuleRequest(
            match={"host": "app.example.test"},
            action={"type": "set_header", "name": "X-Test", "value": "1"},
        ),
        "agent",
    )
    other_run = await _run(store, project)
    other_session = await _session(store, project)
    await service.create_lease(
        other_run.id,
        project.id,
        BrowserAutonomyRequestModel(
            session_id=other_session.id, targets=["https://app.example.test/"]
        ),
        "operator",
    )
    broker = BrowserAutomationBroker(store, service)

    def removal(run_id):
        return ToolInvocation(
            engagement_id=project.id,
            run_id=run_id,
            tool_name="proxy.remove_rule",
            arguments={"rule_id": rule.id},
            workspace=Path(tmp_path),
            idempotency_key=f"remove-{run_id}",
        )

    with pytest.raises(BrowserAutomationRequestError, match="another automation lease"):
        await broker.execute(removal(other_run.id), scope)
    assert (await store.get(type(rule), rule.id)).enabled is True

    result = await broker.execute(removal(run.id), scope)
    assert result.output["enabled"] is False


async def test_scope_revision_invalidates_queued_commands_and_rules(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, scope_id = await _project(store)
    run = await _run(store, project)
    service = BrowserAutomationService(store)
    from nebula.v3.domain import BrowserIdentity, BrowserSession

    identity = BrowserIdentity(engagement_id=project.id, name="Test identity")
    (await store.create(identity))
    session = BrowserSession(
        engagement_id=project.id,
        name="Test session",
        identity_id=identity.id,
        device_owner="desktop-1",
    )
    (await store.create(session))
    lease = await service.create_lease(
        run.id,
        project.id,
        BrowserAutonomyRequestModel(
            session_id=session.id, targets=["https://app.example.test/"]
        ),
        "operator",
    )
    command = await service.enqueue_command(
        lease.id,
        BrowserCommandCreateRequest(
            tab_id="tab-1",
            kind="browser.navigate",
            arguments={"url": "https://app.example.test/"},
        ),
        "agent",
    )
    rule = await service.add_rule(
        lease.id,
        BrowserProxyRuleRequest(
            action={"type": "block"},
        ),
        "agent",
    )
    current_scope = await store.get(ScopePolicy, scope_id)
    (
        await store.update(
            ScopePolicy,
            scope_id,
            {"allowed_domains": ["new.example.test"]},
            expected_revision=current_scope.revision,
        )
    )

    status = await service.status(project.id, run.id)
    assert status.leases[0].status.value == "revoked"
    assert (
        next(item for item in status.commands if item.id == command.id).status
        == BrowserCommandStatus.CANCELLED
    )
    assert next(item for item in status.rules if item.id == rule.id).enabled is False


async def test_credential_use_is_lease_bound_and_stays_as_a_reference(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, _ = await _project(store)
    run = await _run(store, project)
    service = BrowserAutomationService(store)
    from nebula.v3.domain import BrowserIdentity, BrowserSession, RiskClass

    identity = BrowserIdentity(engagement_id=project.id, name="Test identity")
    (await store.create(identity))
    session = BrowserSession(
        engagement_id=project.id,
        name="Test session",
        identity_id=identity.id,
        device_owner="desktop-1",
    )
    (await store.create(session))
    lease = await service.create_lease(
        run.id,
        project.id,
        BrowserAutonomyRequestModel(
            session_id=session.id,
            targets=["https://app.example.test/"],
            allowed_risk_classes=[
                RiskClass.PASSIVE,
                RiskClass.NETWORK_ACTION,
                RiskClass.CREDENTIAL_USE,
            ],
            credential_refs=["vault:credential-1"],
        ),
        "operator",
    )
    command = await service.enqueue_command(
        lease.id,
        BrowserCommandCreateRequest(
            tab_id="tab-1",
            kind="browser.interact",
            arguments={
                "operation": "fill",
                "credential_ref": "vault:credential-1",
                "page_url": "https://app.example.test/login",
                "non_secret_text": "operator@example.test",
            },
        ),
        "agent",
    )
    assert command.arguments["credential_ref"] == "vault:credential-1"
    assert command.arguments["non_secret_text"] == "operator@example.test"
    with pytest.raises(BrowserAutomationRequestError, match="not authorized"):
        (
            await service.enqueue_command(
                lease.id,
                BrowserCommandCreateRequest(
                    tab_id="tab-1",
                    kind="browser.interact",
                    arguments={
                        "operation": "fill",
                        "credential_ref": "vault:other",
                        "page_url": "https://app.example.test/login",
                    },
                ),
                "agent",
            )
        )


async def _leased_service(store: NebulaStore, tmp_path: Path):
    from nebula.v3.domain import BrowserIdentity, BrowserSession

    project, scope_id = await _project(store)
    run = await _run(store, project)
    service = BrowserAutomationService(store)
    identity = await store.create(
        BrowserIdentity(engagement_id=project.id, name="Identity")
    )
    session = await store.create(
        BrowserSession(
            engagement_id=project.id,
            name="Session",
            identity_id=identity.id,
            device_owner="desktop-1",
        )
    )
    lease = await service.create_lease(
        run.id,
        project.id,
        BrowserAutonomyRequestModel(
            session_id=session.id, targets=["https://app.example.test/"]
        ),
        "operator",
    )
    return project, run, service, lease, (await store.get(ScopePolicy, scope_id))


async def test_autonomous_browser_commands_are_enqueued_from_flat_tool_arguments(
    tmp_path, monkeypatch
):
    from nebula.v3.domain import BrowserCommand

    async def scenario() -> None:
        store = NebulaStore(tmp_path / "nebula.db")
        project, run, service, _lease, scope = await _leased_service(store, tmp_path)

        async def already_finished(command_id: str, _timeout: float):
            return await store.get(BrowserCommand, command_id)

        monkeypatch.setattr(service, "wait_for_command", already_finished)
        broker = BrowserAutomationBroker(store, service)

        result = await broker.execute(
            ToolInvocation(
                engagement_id=project.id,
                run_id=run.id,
                tool_name="browser.navigate",
                arguments={
                    "tab_id": "tab-1",
                    "url": "https://app.example.test/docs",
                    "page_url": "https://app.example.test/",
                },
                workspace=Path(tmp_path),
                idempotency_key="navigate-1",
            ),
            scope,
        )

        (command,) = await store.list_entities(BrowserCommand)
        assert result.output["command_id"] == command.id
        assert command.kind == "browser.navigate"
        assert command.tab_id == "tab-1"
        assert command.arguments == {"url": "https://app.example.test/docs"}
        assert command.expected_page_url == "https://app.example.test/"

    (await scenario())


async def test_expected_page_url_does_not_bypass_the_lease_target_check(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    _project_, _run_, service, lease, _scope = await _leased_service(store, tmp_path)

    with pytest.raises(BrowserAutomationRequestError, match="target"):
        (
            await service.enqueue_command(
                lease.id,
                BrowserCommandCreateRequest(
                    tab_id="tab-1",
                    kind="browser.navigate",
                    expected_page_url="https://app.example.test/",
                    arguments={"url": "https://other.example.test/"},
                ),
                "operator",
            )
        )


async def _session(store: NebulaStore, project: Engagement) -> BrowserSession:
    identity = await store.create(
        BrowserIdentity(engagement_id=project.id, name="Test identity")
    )
    # A long-lived Project holds a page of older identities.
    (await seed_older_copies(store, identity))
    return await store.create(
        BrowserSession(
            engagement_id=project.id,
            name="Test session",
            identity_id=identity.id,
            device_owner="desktop-1",
        )
    )


async def test_lease_lookups_reach_records_after_a_page_of_history(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, _ = await _project(store)
    run = await _run(store, project)
    service = BrowserAutomationService(store)
    session = await _session(store, project)
    lease = await service.create_lease(
        run.id,
        project.id,
        BrowserAutonomyRequestModel(
            session_id=session.id, targets=["https://app.example.test/"]
        ),
        "operator",
    )
    (
        await seed_older_copies(
            store,
            lease.model_copy(update={"status": BrowserAutomationLeaseStatus.EXPIRED}),
        )
    )
    assert (await service.active_lease_for_run(run.id)).id == lease.id

    (
        await seed_older_copies(
            store,
            BrowserCommand(
                engagement_id=project.id,
                run_id=run.id,
                lease_id=lease.id,
                session_id=session.id,
                tab_id="tab-1",
                kind="browser.navigate",
                status=BrowserCommandStatus.COMPLETE,
                expires_at=utc_now() + timedelta(minutes=5),
            ),
            vary=lambda index: {"idempotency_key": f"done-{index}"},
        )
    )
    request = BrowserCommandCreateRequest(
        tab_id="tab-1",
        kind="browser.navigate",
        arguments={"url": "https://app.example.test/account"},
        idempotency_key="navigate-account",
    )
    command = await service.enqueue_command(lease.id, request, "agent")
    assert (await service.enqueue_command(lease.id, request, "agent")).id == command.id
    assert (await service.status(project.id, run.id)).commands[-1].id == command.id

    (await service.revoke_run(run.id, "operator stop", "operator"))
    assert (
        await store.get(BrowserCommand, command.id)
    ).status == BrowserCommandStatus.CANCELLED
    assert (
        await store.get(BrowserAutomationLease, lease.id)
    ).status == BrowserAutomationLeaseStatus.REVOKED


async def test_scope_change_revokes_an_active_lease_after_a_page_of_history(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, _ = await _project(store)
    run = await _run(store, project)
    service = BrowserAutomationService(store)
    session = await _session(store, project)
    lease = await service.create_lease(
        run.id,
        project.id,
        BrowserAutonomyRequestModel(
            session_id=session.id, targets=["https://app.example.test/"]
        ),
        "operator",
    )
    (
        await seed_older_copies(
            store,
            lease.model_copy(update={"status": BrowserAutomationLeaseStatus.REVOKED}),
        )
    )

    revoked = await service.invalidate_scope_revision(
        project.id, lease.scope_policy_revision + 1, "operator"
    )

    assert revoked == 1
    assert (
        await store.get(BrowserAutomationLease, lease.id)
    ).status == BrowserAutomationLeaseStatus.REVOKED


pytestmark = pytest.mark.anyio


async def _open_run(store: NebulaStore, tmp_path: Path):
    """A run with two queued commands, a proxy rule and an enabled proxy."""

    project, run, service, lease, _ = await _leased_service(store, tmp_path)
    commands = [
        await service.enqueue_command(
            lease.id,
            BrowserCommandCreateRequest(
                tab_id="tab-1",
                kind="browser.navigate",
                arguments={"url": "https://app.example.test/"},
            ),
            "agent",
        )
        for _ in range(2)
    ]
    rule = await service.add_rule(
        lease.id, BrowserProxyRuleRequest(action={"type": "block"}), "agent"
    )
    session = await store.get(BrowserSession, lease.session_id)
    await store.update(
        BrowserSession,
        session.id,
        {"proxy_enabled": True, "proxy_trust_acknowledged": True},
        expected_revision=session.revision,
    )
    return project, run, service, lease, commands, rule


def _change_each_record_after_it_is_listed(monkeypatch, store: NebulaStore) -> None:
    """The desktop keeps saving to the records a stop has just read."""

    find_entities = store.find_entities
    changed: set[str] = set()

    async def find_then_change(model, filters, **options):
        rows = await find_entities(model, filters, **options)
        for row in rows:
            if row.entity_kind.startswith("browser_") and row.id not in changed:
                changed.add(row.id)
                latest = await store.get(model, row.id)
                await store.update(
                    model,
                    row.id,
                    {"metadata": {"touched": True}}
                    if "metadata" in model.model_fields
                    else {"engagement_id": latest.engagement_id},
                    expected_revision=latest.revision,
                )
        return rows

    monkeypatch.setattr(store, "find_entities", find_then_change)


async def _assert_stopped(store, lease, commands, rule) -> None:
    assert (
        await store.get(BrowserAutomationLease, lease.id)
    ).status == BrowserAutomationLeaseStatus.REVOKED
    for command in commands:
        assert (
            await store.get(BrowserCommand, command.id)
        ).status == BrowserCommandStatus.CANCELLED
    assert (await store.get(type(rule), rule.id)).enabled is False


async def test_emergency_stop_finishes_while_the_browser_saves(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "nebula.db")
    _, run, service, lease, commands, rule = await _open_run(store, tmp_path)
    _change_each_record_after_it_is_listed(monkeypatch, store)

    assert await service.revoke_run(run.id, "Emergency stop", "operator") == 1

    await _assert_stopped(store, lease, commands, rule)
    session = await store.get(BrowserSession, lease.session_id)
    assert session.proxy_enabled is False
    # A repeated stop finds nothing left to end.
    assert await service.revoke_run(run.id, "Emergency stop", "operator") == 0


async def test_emergency_stop_runs_every_step_past_one_that_fails(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "nebula.db")
    _, run, service, lease, commands, rule = await _open_run(store, tmp_path)
    update = store.update_with_operation_event

    async def refuse_first_command(model, entity_id, changes, **options):
        if entity_id == commands[0].id:
            raise RuntimeError("the record cannot be saved")
        return await update(model, entity_id, changes, **options)

    monkeypatch.setattr(store, "update_with_operation_event", refuse_first_command)

    with pytest.raises(RuntimeError, match="cannot be saved"):
        await service.revoke_run(run.id, "Emergency stop", "operator")

    await _assert_stopped(store, lease, commands[1:], rule)
    session = await store.get(BrowserSession, lease.session_id)
    assert session.proxy_enabled is False


async def test_emergency_stop_route_stops_security_tools_when_a_record_fails(
    tmp_path, monkeypatch
):
    from nebula.v3.agent_security_tools import SecurityToolsRuntime

    store = NebulaStore(tmp_path / "nebula.db")
    _, run, _, _, _, _ = await _open_run(store, tmp_path)
    stopped: list[str] = []

    async def refuse(self, *_args):
        raise RuntimeError("the record cannot be saved")

    async def stop(self, engagement_id, *, reason):
        stopped.append(engagement_id)
        return 0

    monkeypatch.setattr(BrowserAutomationService, "revoke_run", refuse)
    monkeypatch.setattr(SecurityToolsRuntime, "stop", stop)
    client = AsyncTestClient(
        create_app(store, auth_token="test-token"), raise_server_exceptions=False
    )
    response = await client.post(
        f"/api/v1/runs/{run.id}/browser-automation/stop",
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 500
    assert stopped == [run.engagement_id]


@pytest.mark.parametrize("path", ["scope_change", "status_poll", "expiry"])
async def test_ended_lease_drops_its_commands_while_the_browser_saves(
    tmp_path, monkeypatch, path
):
    store = NebulaStore(tmp_path / "nebula.db")
    project, run, service, lease, commands, rule = await _open_run(store, tmp_path)
    if path == "expiry":
        latest = await store.get(BrowserAutomationLease, lease.id)
        await store.update(
            BrowserAutomationLease,
            lease.id,
            {"expires_at": latest.created_at + timedelta(milliseconds=1)},
            expected_revision=latest.revision,
        )
    elif path == "status_poll":
        scope = await store.get(ScopePolicy, project.scope_policy_id)
        await store.update(
            ScopePolicy,
            scope.id,
            {"allowed_ports": [443, 8443]},
            expected_revision=scope.revision,
        )
    _change_each_record_after_it_is_listed(monkeypatch, store)

    if path == "scope_change":
        assert (
            await service.invalidate_scope_revision(
                project.id, lease.scope_policy_revision + 1, "operator"
            )
            == 1
        )
    else:
        await service.status(project.id, run.id)

    for command in commands:
        assert (
            await store.get(BrowserCommand, command.id)
        ).status == BrowserCommandStatus.CANCELLED
    assert (await store.get(type(rule), rule.id)).enabled is False
    assert (await store.get(BrowserAutomationLease, lease.id)).status != (
        BrowserAutomationLeaseStatus.ACTIVE
    )


async def test_late_result_is_kept_until_another_claim_takes_the_command(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    _, _, service, _, (first, second), _ = await _open_run(store, tmp_path)

    async def claim_and_expire(command_id: str) -> BrowserCommand:
        claimed = await service.claim_command(
            command_id, BrowserCommandClaimRequest(device_id="desktop-1")
        )
        return await store.update(
            BrowserCommand,
            command_id,
            {"claim_expires_at": utc_now() - timedelta(seconds=1)},
            expected_revision=claimed.revision,
        )

    def result(claimed: BrowserCommand, **changes) -> BrowserCommandResultRequest:
        return BrowserCommandResultRequest(
            **{
                "device_id": "desktop-1",
                "claim_token": claimed.claim_token,
                "state": "complete",
                "result": {"page": "loaded"},
                **changes,
            }
        )

    slow = await claim_and_expire(first.id)
    with pytest.raises(BrowserAutomationRequestError):
        await service.finish_command(first.id, result(slow, claim_token="another"))
    with pytest.raises(BrowserAutomationRequestError):
        await service.finish_command(first.id, result(slow, device_id="desktop-2"))
    finished = await service.finish_command(first.id, result(slow))
    assert finished.status == BrowserCommandStatus.COMPLETE
    assert finished.result == {"page": "loaded"}

    lost = await claim_and_expire(second.id)
    again = await service.claim_command(
        second.id, BrowserCommandClaimRequest(device_id="desktop-1")
    )
    assert again.claim_token != lost.claim_token
    with pytest.raises(BrowserAutomationRequestError, match="does not match"):
        await service.finish_command(second.id, result(lost))


@pytest.mark.parametrize(
    "rule",
    [
        {"match": {"path": "/subscriptions"}, "action": {"type": "block"}},
        {"match": {"path": "/scripts/app.js"}, "action": {"type": "block"}},
        {"action": {"type": "remove_header", "name": "X-Description"}},
        {"action": {"type": "redirect", "url": "https://app.example.test/transcripts"}},
        {"action": {"type": "replace_body", "body": '{"subscriptions": []}'}},
    ],
)
def test_proxy_rule_accepts_ordinary_words_containing_script(rule):
    assert BrowserProxyRuleRequest(**rule).action == rule["action"]


@pytest.mark.parametrize(
    "value",
    [
        "<script>x</script>",
        "<ScRiPt src=//x>",
        "\\u003cscript\\u003e",
        "%3Cscript%3E",
        "<svg:script>",
        "javascript:x()",
        "vbscript:x",
        "text/ecmascript",
        "script-src *",
        "subscription <script>",
        "<descript<script>",
    ],
)
@pytest.mark.parametrize("kind", ["replace_body", "set_header", "ws_replace"])
def test_proxy_rule_still_refuses_script_that_can_reach_a_page(value, kind):
    with pytest.raises(ValueError, match="executable scripts"):
        BrowserProxyRuleRequest(action={"type": kind, "name": "X-A", "value": value})
    with pytest.raises(ValueError, match="executable scripts"):
        BrowserProxyRuleRequest(match={"path": "javascript:"}, action={"type": "block"})


async def test_target_observe_returns_the_newest_nodes_and_crawls(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    project, run, service, lease, scope = await _leased_service(store, tmp_path)
    session = await store.get(BrowserSession, lease.session_id)
    started = utc_now() - timedelta(hours=1)
    common = {
        "engagement_id": project.id,
        "session_id": session.id,
        "identity_id": session.identity_id,
    }
    await store.create_many(
        [
            BrowserSiteNode(
                **common,
                scope_policy_id=scope.id,
                scope_policy_revision=scope.revision,
                url=f"https://app.example.test/{index}",
                created_at=started + timedelta(seconds=index),
            )
            for index in range(505)
        ]
        + [
            BrowserCrawlJob(
                **common,
                start_url=f"https://app.example.test/{index}",
                created_at=started + timedelta(seconds=index),
            )
            for index in range(105)
        ]
    )
    result = await BrowserAutomationBroker(store, service).execute(
        ToolInvocation(
            engagement_id=project.id,
            run_id=run.id,
            tool_name="target.observe",
            arguments={},
            workspace=tmp_path,
            idempotency_key="observe-1",
        ),
        scope,
    )
    nodes, crawls = result.output["site_nodes"], result.output["crawl_jobs"]
    assert (len(nodes), len(crawls)) == (500, 100)
    assert nodes[0]["url"].endswith("/5") and nodes[-1]["url"].endswith("/504")
    assert crawls[0]["start_url"].endswith("/5")
    assert crawls[-1]["start_url"].endswith("/104")
