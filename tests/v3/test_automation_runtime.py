from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import itertools
import json
import socket
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi import HTTPException
import httpx
import uvicorn
from tests.v3.async_test_support import AsyncTestClient as TestClient
from pydantic import ValidationError

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3 import automation_runtime, tool_results, workspace_provenance
from nebula.v3.automation_runtime import (
    AutomationRuntimeUnavailable,
    AutomationRuntimeManager,
    AutomationPolicyDenied,
    CommandApprovalRequired,
    ContainerRuntimeSession,
    ProcessIORequest,
    RunCommandRequest,
    RuntimeBackendProcess,
    RuntimeBackendSession,
)
from nebula.v3.automation_tools import AutomationBroker, PROCESS_IO_NAME
from nebula.v3.browser_tools import AUTONOMOUS_BROWSER_TOOLS
from nebula.v3.domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    AutomationApprovalPolicy,
    AutomationNetworkMode,
    AutomationProjectPolicy,
    AutomationSession,
    AutomationSessionStatus,
    BrowserIdentity,
    BrowserSession,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    CommandExecution,
    CommandExecutionStatus,
    Engagement,
    McpCapabilitySnapshot,
    McpServerProfile,
    McpToolSnapshot,
    McpTransport,
    NativeHookExecution,
    ProviderCapabilityVerification,
    ProviderProfile,
    ProviderVerificationStatus,
    RunnerIsolation,
    RunnerProfile,
    RunBudget,
    RunnerRuntime,
    RunStatus,
    ScopePolicy,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
    VpnProfile,
    WorkspaceProvenanceObservation,
    RiskClass,
    utc_now,
)
from nebula.v3.credential_placeholders import scrub_bytes
from nebula.v3.redaction import redact_text
from nebula.v3.credentials import CredentialCreateRequest, CredentialStore
from nebula.v3.diagnostics import DiagnosticManager
from nebula.v3.mcp import mcp_tool_runtime_name
from nebula.v3.memory_policy import MemoryEnforcementUnavailable
from nebula.v3.runtime_platform import RuntimePlatform
from nebula.v3.setup import create_engagement_with_default_scope
from nebula.v3.runtime_integration_effects import HostIntegrationEffects
from nebula.v3.storage import ConflictError, NebulaStore, NotFoundError
from nebula.v3.tool_results import (
    ToolOutputAccessError,
    ToolOutputQueryError,
    ToolOutputService,
    WorkspaceOutputService,
    sanitize_model_history_result,
)
from nebula.v3.tools import (
    AmbiguousToolState,
    ApprovalRequired,
    PolicyDenied,
    ToolInvocation,
)


IMAGE = "registry.invalid/nebula-automation@sha256:" + "a" * 64


class DurableTestKeyring:
    __module__ = "keyring.backends.SecretService"
    priority = 1

    def __init__(self):
        self.values = {}

    def set_password(self, service_name, username, password):
        self.values[(service_name, username)] = password

    def get_password(self, service_name, username):
        return self.values.get((service_name, username))

    def delete_password(self, service_name, username):
        self.values.pop((service_name, username), None)


def test_all_target_scope_compiles_to_dual_stack_all_port_egress():
    rules, domains = AutomationRuntimeManager._network_boundary(
        AutomationProjectPolicy(engagement_id="eng-1", network_enabled=True),
        ScopePolicy(engagement_id="eng-1", allow_all_targets=True),
    )

    assert domains == []
    assert [(rule.address, rule.all_ports, rule.ports) for rule in rules] == [
        ("0.0.0.0/0", True, []),
        ("::/0", True, []),
    ]


class FakeProcess(RuntimeBackendProcess):
    def __init__(self, output: bytes, *, stays_running: bool = False) -> None:
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.writes: list[bytes] = []
        # What the runtime put in the process environment, e.g. the results
        # URL and key a background command posts with.
        self.extra_env: dict[str, str] = {}
        self._done: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self.stdout.feed_data(output)
        if not stays_running:
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self._done.set_result(0)

    async def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def wait(self) -> int:
        return await self._done

    async def terminate(self) -> None:
        if not self._done.done():
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self._done.set_result(-15)


class FakeSession(RuntimeBackendSession):
    def __init__(self, *, network_granted: bool, workspace: Path) -> None:
        self._network_enabled = network_granted
        self.workspace = workspace
        self.enable_count = 0
        self.closed = False
        self.processes: list[FakeProcess] = []

    @property
    def network_enabled(self) -> bool:
        return self._network_enabled

    async def enable_network(self) -> None:
        self._network_enabled = True
        self.enable_count += 1

    async def run(
        self,
        process_id: str,
        command: str,
        cwd: str,
        extra_env: dict[str, str] | None = None,
    ) -> FakeProcess:
        del process_id
        if command == "write-generated-file":
            (self.workspace / cwd / "generated.txt").write_text(
                "generated", encoding="utf-8"
            )
        output = (
            b"\x00\xffbinary-output-continues"
            if command == "binary-output"
            else f"cwd={cwd} command={command}\n".encode()
        )
        process = FakeProcess(
            output,
            stays_running=command == "wait-forever",
        )
        process.extra_env = dict(extra_env or {})
        self.processes.append(process)
        return process

    async def close(self) -> None:
        self.closed = True
        for process in self.processes:
            await process.terminate()


async def on_boundary(manager, engagement_id):
    """Opt a test project into on_boundary; new projects default to never."""
    current = await manager.project_policy(engagement_id)
    await manager.update_project_policy(
        engagement_id,
        approval_policy=AutomationApprovalPolicy.ON_BOUNDARY,
        network_enabled=current.network_enabled,
        runner_profile_id=current.runner_profile_id,
        vpn_profile_id=current.vpn_profile_id,
        max_timeout_ms=current.max_timeout_ms,
        expected_revision=current.revision,
    )


async def runtime(tmp_path: Path, *, workspace_parent: Path | None = None):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Runtime test"))
    scope = await store.create(
        ScopePolicy(
            id=f"scope:{engagement.id}",
            engagement_id=engagement.id,
            allowed_cidrs=["203.0.113.0/24"],
            allowed_ports=[443],
        )
    )
    engagement = await store.update(
        Engagement,
        engagement.id,
        {"scope_policy_id": scope.id},
        expected_revision=engagement.revision,
    )
    # This fixture represents projects created before Host became the default.
    # Keep its Docker policy explicit so existing runtime tests retain that mode.
    (
        await store.create(
            AutomationProjectPolicy(
                id=str(
                    uuid5(NAMESPACE_URL, f"nebula:automation-policy:{engagement.id}")
                ),
                engagement_id=engagement.id,
                execution_mode="docker",
            )
        )
    )
    (
        await store.create(
            RunnerProfile(
                id="runner",
                name="Docker",
                runtime=RunnerRuntime.DOCKER,
                executable="/usr/bin/docker",
                platform="linux/amd64",
                isolation=RunnerIsolation.ROOTLESS,
                healthy=True,
            )
        )
    )
    workspace = (
        workspace_parent / engagement.id
        if workspace_parent is not None
        else tmp_path / "workspaces" / engagement.id
    )
    workspace.mkdir(parents=True)
    sessions: list[FakeSession] = []

    async def launch(configuration):
        session = FakeSession(
            network_granted=configuration.network_granted,
            workspace=configuration.workspace,
        )
        sessions.append(session)
        return session

    manager = AutomationRuntimeManager(
        store=store,
        artifact_store=artifacts,
        data_root=tmp_path,
        workspace_resolver=lambda _engagement_id: workspace,
        runtime_image=IMAGE,
        session_factory=launch,
    )
    return manager, store, artifacts, engagement, sessions


async def test_host_session_refuses_project_relink_after_workspace_resolution(tmp_path):
    manager, store, _, project, _ = await runtime(tmp_path)
    old = tmp_path / "workspaces" / project.id
    new = tmp_path / "new-workspace"
    new.mkdir()
    project = await store.update(
        Engagement,
        project.id,
        {"workspace_path": str(old)},
        expected_revision=project.revision,
    )
    policy = await manager.project_policy(project.id)
    (
        await store.update(
            AutomationProjectPolicy,
            policy.id,
            {"execution_mode": "host", "host_access_acknowledged": True},
            expected_revision=policy.revision,
        )
    )
    read_policy = manager.project_policy

    async def relink_after_project_read(engagement_id):
        manager.project_policy = read_policy
        policy = await read_policy(engagement_id)
        (
            await store.relink_project_workspace(
                project.id, str(new), expected_revision=project.revision
            )
        )
        return policy

    manager.project_policy = relink_after_project_read

    async def attempt():
        with pytest.raises(ConflictError, match="Project workspace changed"):
            await manager._get_or_create_session(
                engagement_id=project.id, owner_kind="api", owner_id="late-start"
            )

    (await attempt())
    assert (await store.count(AutomationSession, engagement_id=project.id)) == 0
    assert (await store.get(Engagement, project.id)).workspace_path == str(new)


def command_hook(
    workspace: Path,
    log: Path,
    *,
    name: str = "command-policy",
    block: bool = False,
    inherit_to_descendants: bool = False,
    events: tuple[str, ...] = ("tool.before", "tool.after"),
) -> None:
    directory = workspace / ".agents" / "hooks" / name
    directory.mkdir(parents=True)
    script = directory / "run.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "event = json.load(sys.stdin)\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(event, sort_keys=True) + '\\n')\n"
        + (
            "if event['event'] == 'tool.before':\n    raise SystemExit(9)\n"
            if block
            else ""
        ),
        encoding="utf-8",
    )
    script.chmod(0o700)
    (directory / "hook.json").write_text(
        json.dumps(
            {
                "version": 1,
                "name": name,
                "events": list(events),
                "command": ["run.py"],
                "timeout_seconds": 5,
                "side_effects": "none",
                "failure_policy": "block",
                "inherit_to_descendants": inherit_to_descendants,
            }
        ),
        encoding="utf-8",
    )


def shared_ancestor_search_hook(workspace: Path) -> None:
    """Install the small native-hook policy fixture under a shared ancestor."""

    fixture_root = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "shared_ancestor_search_policy"
        / "hooks"
    )
    hook_root = workspace / ".agents" / "hooks"
    hook_root.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(fixture_root, hook_root)


def tool_invocation(engagement, workspace: Path, name: str, arguments: dict, step: int):
    return ToolInvocation(
        engagement_id=engagement.id,
        run_id="turn-1",
        origin=ToolCallOrigin.CHAT,
        chat_session_id="chat-1",
        chat_turn_id="turn-1",
        tool_name=name,
        arguments=arguments,
        workspace=workspace,
        idempotency_key=f"chat:turn-1:step:{step}",
        requested_by="chat-assistant",
    )


async def create_tool_chat(store: NebulaStore, engagement: Engagement) -> None:
    (
        await store.create(
            ChatSession(
                id="chat-1",
                engagement_id=engagement.id,
                title="Command hook test",
                provider_profile_id="provider-1",
                model="test-model",
            )
        )
    )
    (
        await store.create(
            ChatTurn(
                id="turn-1",
                engagement_id=engagement.id,
                session_id="chat-1",
                provider_profile_id="provider-1",
                model="test-model",
                status=ChatTurnStatus.ROUTING,
                tools_enabled=True,
            )
        )
    )


async def test_command_tools_run_automatic_project_hooks_before_and_after(tmp_path):
    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        (await create_tool_chat(store, engagement))
        workspace = tmp_path / "workspaces" / engagement.id
        log = tmp_path / "command-hooks.jsonl"
        command_hook(workspace, log)
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )
        command = await broker.execute(
            tool_invocation(
                engagement, workspace, "run_command", {"command": "echo hook-ok"}, 1
            ),
            (await store.get(ScopePolicy, f"scope:{engagement.id}")),
        )
        await broker.execute(
            tool_invocation(
                engagement,
                workspace,
                PROCESS_IO_NAME,
                {"process_id": command.receipt.process_id, "action": "poll"},
                2,
            ),
            (await store.get(ScopePolicy, f"scope:{engagement.id}")),
        )

        events = [json.loads(line) for line in log.read_text().splitlines()]
        assert [item["event"] for item in events] == [
            "tool.before",
            "tool.after",
            "tool.before",
            "tool.after",
        ]
        assert [item["payload"]["tool_name"] for item in events] == [
            "run_command",
            "run_command",
            "process_io",
            "process_io",
        ]
        assert all(
            item["payload"]["workspace_path"] == str(workspace.resolve())
            for item in events
        )
        assert events[1]["payload"]["status"] == "completed"
        assert all(
            item["workspace_provenance"]["schema"] == "nebula.workspace-provenance/v1"
            for item in events
        )
        assert all(
            item["workspace_provenance"]["actor_id"] == "chat:chat-1" for item in events
        )
        executions = await store.list_entities(NativeHookExecution)
        assert len(executions) == 4
        assert all(item.owner_id == "chat-1" for item in executions)

    (await scenario())


async def test_before_only_tool_hook_takes_no_unfinished_workspace_baseline(
    tmp_path, monkeypatch
):
    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        (await create_tool_chat(store, engagement))
        workspace = tmp_path / "workspaces" / engagement.id
        log = tmp_path / "command-hooks.jsonl"
        command_hook(workspace, log, events=("tool.before",))
        snapshots: list[Path] = []
        original = workspace_provenance.snapshot

        def counted(path, **kwargs):
            snapshots.append(path)
            return original(path, **kwargs)

        monkeypatch.setattr(workspace_provenance, "snapshot", counted)
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )
        await broker.execute(
            tool_invocation(
                engagement, workspace, "run_command", {"command": "echo hook-ok"}, 1
            ),
            (await store.get(ScopePolicy, f"scope:{engagement.id}")),
        )

        [event] = [json.loads(line) for line in log.read_text().splitlines()]
        assert event["event"] == "tool.before"
        receipt = event["workspace_provenance"]
        assert receipt["schema"] == "nebula.workspace-provenance/v1"
        assert receipt["actor_id"] == "chat:chat-1"
        assert receipt["supported"] is False
        assert receipt["unsupported_reason"] == "no_tool_after_hook"
        # Nothing would ever finish the baseline, so none is hashed or stored.
        assert snapshots == []
        assert (await store.list_entities(WorkspaceProvenanceObservation)) == []

    (await scenario())


async def test_after_only_tool_hook_still_receives_a_finished_observation(tmp_path):
    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        (await create_tool_chat(store, engagement))
        workspace = tmp_path / "workspaces" / engagement.id
        log = tmp_path / "command-hooks.jsonl"
        command_hook(workspace, log, events=("tool.after",))
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )
        await broker.execute(
            tool_invocation(
                engagement, workspace, "run_command", {"command": "echo hook-ok"}, 1
            ),
            (await store.get(ScopePolicy, f"scope:{engagement.id}")),
        )

        [event] = [json.loads(line) for line in log.read_text().splitlines()]
        assert event["event"] == "tool.after"
        receipt = event["workspace_provenance"]
        assert receipt["unsupported_reason"] != "tool_baseline_is_missing"
        assert receipt["status"] == "complete"
        [observation] = await store.list_entities(WorkspaceProvenanceObservation)
        assert observation.status == "complete"

    (await scenario())


async def observed_tools(tmp_path):
    """A Git workspace whose command calls are observed for a tool.after hook."""

    manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
    await create_tool_chat(store, engagement)
    workspace = tmp_path / "workspaces" / engagement.id
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    command_hook(workspace, tmp_path / "command-hooks.jsonl")
    broker = AutomationBroker(
        manager=manager,
        store=store,
        output_service=ToolOutputService(store, artifacts),
    )
    scope = await store.get(ScopePolicy, f"scope:{engagement.id}")
    provenance = workspace_provenance.WorkspaceProvenanceService(store)

    async def other_chat(name: str) -> str:
        """The confidence of another chat's change to one file."""

        identity = {
            "engagement_id": engagement.id,
            "scope_kind": "turn",
            "scope_id": f"other-{name}",
        }
        await provenance.begin(
            workspace,
            **identity,
            actor_id="chat:other",
            owner_kind="chat",
            owner_id="other",
            chat_session_id=None,
            chat_turn_id=None,
        )
        (workspace / name).write_text(name, encoding="utf-8")
        return (await provenance.finish(workspace, **identity)).confidence

    return manager, store, engagement, workspace, broker, scope, other_chat


async def start_hanging_command(store, broker, invocation, scope):
    task = asyncio.create_task(broker.execute(invocation, scope))
    for _ in range(400):
        if [
            call
            for call in await store.list_entities(ToolCall)
            if call.status == ToolCallStatus.RUNNING
        ]:
            return task
        await asyncio.sleep(0.02)
    raise AssertionError("the command did not start")


async def test_cancelled_command_does_not_leave_its_workspace_observation_open(
    tmp_path, monkeypatch
):
    (
        manager,
        store,
        engagement,
        workspace,
        broker,
        scope,
        other_chat,
    ) = await observed_tools(tmp_path)

    async def hang(**_arguments):
        (workspace / "partial.txt").write_text("partial", encoding="utf-8")
        await asyncio.sleep(60)

    monkeypatch.setattr(manager, "run_command", hang)
    task = await start_hanging_command(
        store,
        broker,
        tool_invocation(engagement, workspace, "run_command", {"command": "x"}, 1),
        scope,
    )
    assert await other_chat("during.txt") == "uncertain_parallel_turns"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    [observation] = await store.find_entities(
        WorkspaceProvenanceObservation, {"scope_kind": "tool"}
    )
    assert observation.status == "complete"
    assert "partial.txt" in [row["path"] for row in observation.mutations]
    assert await other_chat("after.txt") == "exact"


async def test_command_waiting_for_approval_is_observed_only_once_it_runs(tmp_path):
    (
        manager,
        store,
        engagement,
        workspace,
        broker,
        scope,
        other_chat,
    ) = await observed_tools(tmp_path)
    policy = await manager.project_policy(engagement.id)
    await manager.update_project_policy(
        engagement.id,
        approval_policy=AutomationApprovalPolicy.ALWAYS,
        network_enabled=False,
        runner_profile_id="runner",
        max_timeout_ms=30_000,
        expected_revision=policy.revision,
    )

    async def ask(step: int):
        invocation = tool_invocation(
            engagement, workspace, "run_command", {"command": f"echo {step}"}, step
        )
        with pytest.raises(ApprovalRequired) as paused:
            await broker.execute(invocation, scope)
        return invocation, paused.value.approval

    # Denied or never answered: nothing of it ran, so nothing overlaps it.
    await ask(1)
    assert await other_chat("while-waiting.txt") == "exact"

    invocation, approval = await ask(2)
    assert await other_chat("before-approval.txt") == "exact"
    approved = await store.update(
        Approval,
        approval.id,
        {
            "status": ApprovalStatus.APPROVED,
            "decided_by": "operator",
            "decided_at": utc_now(),
        },
        expected_revision=approval.revision,
    )
    await broker.execute(invocation, scope, approval=approved)

    observation = await workspace_provenance.WorkspaceProvenanceService(store).get(
        engagement_id=engagement.id, scope_kind="tool", scope_id=approval.tool_call_id
    )
    assert (observation.status, observation.confidence) == ("complete", "exact")
    # Another chat's change made during the wait is not this command's.
    assert observation.mutations == []
    assert "before-approval.txt" in [
        row["path"] for row in observation.attribution["other"]
    ]


async def test_startup_closes_observations_of_a_dead_core_but_not_of_a_live_command(
    tmp_path, monkeypatch
):
    (
        manager,
        store,
        engagement,
        workspace,
        _broker,
        _scope,
        other_chat,
    ) = await observed_tools(tmp_path)
    provenance = workspace_provenance.WorkspaceProvenanceService(store)
    policy = await manager.project_policy(engagement.id)

    async def left_running(name: str, mode: str) -> None:
        """What a killed Core leaves of a command it was running."""

        await provenance.begin(
            workspace,
            engagement_id=engagement.id,
            scope_kind="tool",
            scope_id=f"call-{name}",
            actor_id=f"chat:{name}",
            owner_kind="chat",
            owner_id=name,
            chat_session_id=None,
            chat_turn_id=None,
        )
        session = await store.create(
            AutomationSession(
                engagement_id=engagement.id,
                execution_mode=mode,
                owner_kind="chat",
                owner_id=name,
                runtime_image=IMAGE,
                runtime_digest="sha256:" + "a" * 64,
                runner_profile_id="runner",
                runner_profile_revision=1,
                policy_id=policy.id,
                policy_revision=policy.revision,
                status=AutomationSessionStatus.READY,
            )
        )
        await store.create(
            CommandExecution(
                id=manager._execution_id(f"process-{name}"),
                engagement_id=engagement.id,
                session_id=session.id,
                process_id=f"process-{name}",
                command="sleep 3600",
                command_sha256="0" * 64,
                runtime_digest="sha256:" + "a" * 64,
                policy_revision=policy.revision,
                metadata={"tool_call_id": f"call-{name}"},
            )
        )

    async def still_open() -> set[str]:
        return {
            item.scope_id
            for item in await store.find_entities(
                WorkspaceProvenanceObservation, {"status": "active"}
            )
        }

    await left_running("ended", "host")
    await left_running("survivor", "host")
    await left_running("container", "docker")
    # A process_io call was working on the surviving command.
    polling = await store.create(
        ToolCall(
            id="call-polling",
            engagement_id=engagement.id,
            run_id="turn-poll",
            risk_class=RiskClass.LOCAL_READ,
            chat_session_id="chat-poll",
            chat_turn_id="turn-poll",
            origin=ToolCallOrigin.CHAT,
            tool_name="process_io",
            arguments={"process_id": "process-survivor"},
        )
    )
    await provenance.begin(
        workspace,
        engagement_id=engagement.id,
        scope_kind="tool",
        scope_id=polling.id,
        actor_id="chat:poll",
        owner_kind="chat",
        owner_id="poll",
        chat_session_id=None,
        chat_turn_id=None,
    )
    # The runner cannot be reached, and one Host command resists the reaper.
    healthy = False
    survivors = {"process-survivor"}

    class Runner:
        async def available(self):
            return healthy, "checked"

        async def _force_remove(self, _name):
            return None

    async def reap():
        return 0

    monkeypatch.setattr(manager, "_runner", lambda *_args, **_kwargs: Runner())
    monkeypatch.setattr(manager, "_reap_orphaned_host_processes", reap)
    monkeypatch.setattr(
        "nebula.v3.automation_runtime.marked_identities",
        lambda _kind: survivors,
        raising=False,
    )
    # Core's start does not wait for this clean-up.
    started = manager.startup_complete = asyncio.Event()
    await manager.startup()
    assert "call-ended" in await still_open()
    # A handoff ends it, so its writes cannot disturb the checkpoint.
    await manager.release_idle_sessions_for_handoff(engagement.id)
    assert manager._observation_task.cancelled()
    started.set()
    await manager.startup()
    await manager._observation_task

    assert await still_open() == {"call-survivor", "call-container", "call-polling"}
    ended = await provenance.get(
        engagement_id=engagement.id, scope_kind="tool", scope_id="call-ended"
    )
    assert ended.unsupported_reason == "owner_process_ended"
    assert await other_chat("during.txt") == "uncertain_parallel_turns"

    healthy = True
    survivors.clear()
    await manager.startup()
    await manager._observation_task
    assert await still_open() == set()
    assert await other_chat("after.txt") == "exact"


async def test_blocking_before_hook_denies_command_before_runtime_execution(tmp_path):
    async def scenario():
        manager, store, artifacts, engagement, sessions = await runtime(tmp_path)
        (await create_tool_chat(store, engagement))
        workspace = tmp_path / "workspaces" / engagement.id
        command_hook(workspace, tmp_path / "blocked-hooks.jsonl", block=True)
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )
        invocation = tool_invocation(
            engagement, workspace, "run_command", {"command": "echo must-not-run"}, 1
        )

        with pytest.raises(PolicyDenied, match="required project hook"):
            await broker.execute(
                invocation, (await store.get(ScopePolicy, f"scope:{engagement.id}"))
            )

        assert sessions == []
        [call] = await store.list_entities(ToolCall)
        assert call.status == ToolCallStatus.DENIED
        assert (await store.list_entities(CommandExecution)) == []
        [observation] = await store.list_entities(WorkspaceProvenanceObservation)
        assert observation.status == "complete"

    (await scenario())


async def test_inherited_blocking_before_hook_denies_nested_workspace_command(tmp_path):
    async def scenario():
        repository = tmp_path / "repository"
        repository.mkdir()
        (repository / ".git").mkdir()
        manager, store, artifacts, engagement, sessions = await runtime(
            tmp_path, workspace_parent=repository / "projects"
        )
        (await create_tool_chat(store, engagement))
        workspace = repository / "projects" / engagement.id
        log = tmp_path / "inherited-blocked-hooks.jsonl"
        command_hook(
            repository,
            log,
            name="shared-repo-search-routing",
            block=True,
            inherit_to_descendants=True,
        )
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )

        with pytest.raises(PolicyDenied, match="required project hook"):
            await broker.execute(
                tool_invocation(
                    engagement,
                    workspace,
                    "run_command",
                    {"command": "echo must-not-run"},
                    1,
                ),
                (await store.get(ScopePolicy, f"scope:{engagement.id}")),
            )

        [event] = [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]
        assert event["payload"]["workspace_path"] == str(workspace.resolve())
        assert sessions == []
        [call] = await store.list_entities(ToolCall)
        assert call.status == ToolCallStatus.DENIED
        [execution] = await store.list_entities(NativeHookExecution)
        assert execution.hook_id == "shared-repo-search-routing"
        assert (await store.list_entities(CommandExecution)) == []

    (await scenario())


async def test_inherited_shared_search_hook_blocks_broad_search_and_allows_known_file(
    tmp_path,
):
    async def scenario():
        repository = tmp_path / "repository"
        repository.mkdir()
        (repository / ".git").mkdir()
        manager, store, artifacts, engagement, sessions = await runtime(
            tmp_path, workspace_parent=repository / "projects"
        )
        (await create_tool_chat(store, engagement))
        workspace = repository / "projects" / engagement.id
        (workspace / "AGENTS.md").write_text("fixture input\n", encoding="utf-8")
        shared_ancestor_search_hook(repository)
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )

        projects_root = repository / "projects"
        broad_searches = (
            f"rg needle {projects_root}",
            f"grep -R needle {projects_root}",
        )
        for step, command in enumerate(broad_searches, start=1):
            with pytest.raises(PolicyDenied, match="required project hook") as denied:
                await broker.execute(
                    tool_invocation(
                        engagement,
                        workspace,
                        "run_command",
                        {"command": command},
                        step,
                    ),
                    (await store.get(ScopePolicy, f"scope:{engagement.id}")),
                )

            execution = (await store.list_entities(NativeHookExecution))[-1]
            assert execution.hook_id == "shared-repo-search-routing"
            assert execution.status != "complete"
            assert "repo_search_guard (run_command)" in execution.stderr
            assert "capability_search" in execution.stderr
            # The manifest's routing target, not the hook's output, names the
            # tool the denial sends the model to.
            assert denied.value.route_to == ("capability_search",)
            assert sessions == []
            assert (await store.list_entities(CommandExecution)) == []

        allowed = await broker.execute(
            tool_invocation(
                engagement,
                workspace,
                "run_command",
                {"command": "rg needle AGENTS.md"},
                3,
            ),
            (await store.get(ScopePolicy, f"scope:{engagement.id}")),
        )

        assert allowed.receipt.status == CommandExecutionStatus.COMPLETED
        assert len(sessions) == 1
        assert (await store.list_entities(NativeHookExecution))[-1].status == "complete"

    (await scenario())


async def test_inherited_shared_search_hook_blocks_shell_stdin_search_before_process_write(
    tmp_path,
):
    async def scenario():
        repository = tmp_path / "repository"
        repository.mkdir()
        (repository / ".git").mkdir()
        manager, store, artifacts, engagement, sessions = await runtime(
            tmp_path, workspace_parent=repository / "projects"
        )
        (await create_tool_chat(store, engagement))
        workspace = repository / "projects" / engagement.id
        (workspace / "subdir").mkdir()
        (workspace / "AGENTS.md").write_text("fixture input\n", encoding="utf-8")
        shared_ancestor_search_hook(repository)
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )
        command = await broker.execute(
            tool_invocation(
                engagement,
                workspace,
                "run_command",
                {"command": "bash", "cwd": "subdir", "background": True},
                1,
            ),
            (await store.get(ScopePolicy, f"scope:{engagement.id}")),
        )

        with pytest.raises(PolicyDenied, match="required project hook"):
            invocation = tool_invocation(
                engagement,
                workspace,
                PROCESS_IO_NAME,
                {
                    "process_id": command.receipt.process_id,
                    "action": "write",
                    "input": f"rg needle {repository / 'projects'}\n",
                },
                2,
            )
            payload = await broker._hook_payload(invocation, "payload-contract-probe")
            assert payload["workspace_path"] == str(workspace.resolve())
            assert payload["process_context"] == {
                "command": "bash",
                "cwd": "subdir",
                "status": "running",
            }
            await broker.execute(
                invocation,
                (await store.get(ScopePolicy, f"scope:{engagement.id}")),
            )

        [blocked_execution] = (await store.list_entities(NativeHookExecution))[-1:]
        assert blocked_execution.hook_id == "shared-repo-search-routing"
        assert "repo_search_guard (process_io shell write)" in blocked_execution.stderr
        assert "capability_search" in blocked_execution.stderr
        assert sessions[0].processes[0].writes == []

        allowed = await broker.execute(
            tool_invocation(
                engagement,
                workspace,
                PROCESS_IO_NAME,
                {
                    "process_id": command.receipt.process_id,
                    "action": "write",
                    "input": "rg needle AGENTS.md\n",
                },
                3,
            ),
            (await store.get(ScopePolicy, f"scope:{engagement.id}")),
        )
        assert allowed.receipt.process_id == command.receipt.process_id
        assert sessions[0].processes[0].writes == [b"rg needle AGENTS.md\n"]

    (await scenario())


async def test_inherited_shared_search_hook_blocks_process_write_without_parent_context(
    tmp_path,
):
    async def scenario():
        repository = tmp_path / "repository"
        repository.mkdir()
        manager, store, artifacts, engagement, sessions = await runtime(
            tmp_path, workspace_parent=repository / "projects"
        )
        (await create_tool_chat(store, engagement))
        workspace = repository / "projects" / engagement.id
        shared_ancestor_search_hook(repository)
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )

        with pytest.raises(PolicyDenied, match="required project hook"):
            await broker.execute(
                tool_invocation(
                    engagement,
                    workspace,
                    PROCESS_IO_NAME,
                    {
                        "process_id": "missing-parent-process",
                        "action": "write",
                        "input": "rg needle .\n",
                    },
                    1,
                ),
                (await store.get(ScopePolicy, f"scope:{engagement.id}")),
            )

        [execution] = await store.list_entities(NativeHookExecution)
        assert "parent process context is unavailable" in execution.stderr
        assert sessions == []
        assert (await store.list_entities(CommandExecution)) == []

    (await scenario())


async def test_inherited_shared_search_hook_enforces_real_host_run_command_and_process_io(
    tmp_path,
):
    async def scenario():
        repository = tmp_path / "repository"
        repository.mkdir()
        (repository / ".git").mkdir()
        manager, store, artifacts, engagement, _fake_sessions = await runtime(
            tmp_path, workspace_parent=repository / "projects"
        )
        (await create_tool_chat(store, engagement))
        workspace = repository / "projects" / engagement.id
        (workspace / "AGENTS.md").write_text("needle\n", encoding="utf-8")
        shared_ancestor_search_hook(repository)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=False,
                runner_profile_id=None,
                max_timeout_ms=5_000,
                execution_mode="host",
                host_access_acknowledged=True,
            )
        )
        manager.runtime_image = ""
        manager.runtime_digest = ""
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
            execution_mode="host",
        )
        scope = await store.get(ScopePolicy, f"scope:{engagement.id}")

        with pytest.raises(PolicyDenied, match="required project hook"):
            await broker.execute(
                tool_invocation(
                    engagement,
                    workspace,
                    "run_command",
                    {"command": f"grep -R needle {repository / 'projects'}"},
                    1,
                ),
                scope,
            )
        [blocked_hook] = await store.list_entities(NativeHookExecution)
        assert blocked_hook.hook_id == "shared-repo-search-routing"
        assert "capability_search" in blocked_hook.stderr
        assert (await store.list_entities(CommandExecution)) == []

        allowed = await broker.execute(
            tool_invocation(
                engagement,
                workspace,
                "run_command",
                {"command": "grep -n needle AGENTS.md"},
                2,
            ),
            scope,
        )
        assert allowed.receipt.exit_code == 0
        assert any(
            preview.kind == "stdout" and "needle" in preview.text
            for preview in allowed.receipt.output_preview
        )
        allowed_execution = (await store.list_entities(CommandExecution))[-1]
        persisted = await store.get(AutomationSession, allowed_execution.session_id)
        assert persisted.execution_mode == "host"
        assert persisted.metadata["network_boundary"] == "host_os"

        shell = await broker.execute(
            tool_invocation(
                engagement,
                workspace,
                "run_command",
                {"command": "bash", "cwd": ".", "background": True},
                3,
            ),
            scope,
        )
        process_id = shell.receipt.process_id
        shell_execution = (await store.list_entities(CommandExecution))[-1]
        process_session_id = shell_execution.session_id
        try:
            denied_write = tool_invocation(
                engagement,
                workspace,
                PROCESS_IO_NAME,
                {
                    "process_id": process_id,
                    "action": "write",
                    "input": f"rg needle {repository / 'projects'}\n",
                },
                4,
            )
            payload = await broker._hook_payload(denied_write, "host-process-context")
            assert payload["workspace_path"] == str(workspace.resolve())
            assert payload["process_context"] == {
                "command": "bash",
                "cwd": ".",
                "status": "running",
            }
            with pytest.raises(PolicyDenied, match="required project hook"):
                await broker.execute(denied_write, scope)
            [blocked_write] = (await store.list_entities(NativeHookExecution))[-1:]
            assert blocked_write.hook_id == "shared-repo-search-routing"
            assert "process_io shell write" in blocked_write.stderr
            assert "capability_search" in blocked_write.stderr

            allowed_write = await broker.execute(
                tool_invocation(
                    engagement,
                    workspace,
                    PROCESS_IO_NAME,
                    {
                        "process_id": process_id,
                        "action": "write",
                        "input": "grep -n needle AGENTS.md\n",
                    },
                    5,
                ),
                scope,
            )
            assert allowed_write.receipt.process_id == process_id
        finally:
            await manager.close_session(process_session_id)

    (await scenario())


async def test_general_command_reuses_session_and_persists_artifacts(tmp_path):
    async def scenario():
        manager, store, artifacts, engagement, sessions = await runtime(tmp_path)

        first = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="chat-1",
            request=RunCommandRequest(command="rg needle .", cwd="."),
        )
        second = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="chat-1",
            request=RunCommandRequest(command="python -V", cwd="."),
        )

        assert len(sessions) == 1
        assert first.session_id == second.session_id
        assert first.status == CommandExecutionStatus.COMPLETED
        assert "rg needle" in first.stdout
        execution = await store.get(CommandExecution, first.execution_id)
        assert execution.command_sha256
        assert execution.stdout_artifact_id
        assert execution.redacted_stdout_artifact_id
        assert artifacts.read(
            (await store.get_by_kind("artifacts", execution.stdout_artifact_id))
        )

        closed = await manager.close_session(first.session_id)
        assert closed.status == AutomationSessionStatus.CLOSED
        assert sessions[0].closed is True

    (await scenario())


async def test_process_wrapper_accepts_an_existing_process_group(tmp_path):
    async def scenario():
        pid_file = tmp_path / "process.pid"
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/python3",
            "-c",
            ContainerRuntimeSession._PROCESS_WRAPPER,
            str(pid_file),
            "printf wrapper-ok",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout, stderr = await process.communicate()

        assert process.returncode == 0, stderr.decode()
        assert stdout == b"wrapper-ok"
        assert int(pid_file.read_text(encoding="ascii")) > 1

    (await scenario())


async def test_communicate_accepts_discarded_stderr():
    async def scenario():
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/python3",
            "-c",
            "import sys; print('output'); print('discarded', file=sys.stderr)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, stderr = await automation_runtime._communicate(process, timeout=5)

        assert stdout == b"output\n"
        assert stderr == b""

    (await scenario())


async def test_communicate_preserves_timeout_when_process_exits_during_kill():
    class ExitedProcess:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(60)

        def kill(self):
            raise ProcessLookupError

        async def wait(self):
            return 0

    async def scenario():
        with pytest.raises(
            automation_runtime.AutomationRuntimeUnavailable,
            match="container runtime operation timed out",
        ):
            await automation_runtime._communicate(ExitedProcess(), timeout=0.001)

    (await scenario())


async def test_startup_removes_exact_orphan_runtime_and_gateway_names(
    tmp_path, monkeypatch
):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        policy = await manager.project_policy(engagement.id)
        session = await store.create(
            AutomationSession(
                id="A4D6F5D0-BC17-4A90-8878-21A93F805EB9",
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id="orphan-owner",
                runtime_image=IMAGE,
                runtime_digest="sha256:" + "a" * 64,
                runner_profile_id="runner",
                runner_profile_revision=1,
                policy_id=policy.id,
                policy_revision=policy.revision,
                status=AutomationSessionStatus.READY,
            )
        )
        (
            await store.create(
                CommandExecution(
                    id=manager._execution_id("orphan-process"),
                    engagement_id=engagement.id,
                    session_id=session.id,
                    process_id="orphan-process",
                    command="sleep 3600",
                    command_sha256="0" * 64,
                    runtime_digest="sha256:" + "a" * 64,
                    policy_revision=policy.revision,
                )
            )
        )

        class CleanupRunner:
            def __init__(self):
                self.removed = []

            async def available(self):
                return True, "verified"

            async def _force_remove(self, name):
                self.removed.append(name)

        cleanup_runner = CleanupRunner()
        monkeypatch.setattr(
            manager, "_runner", lambda *_args, **_kwargs: cleanup_runner
        )

        await manager.startup()

        expected = "nebula-runtime-a4d6f5d0bc174a90887821a93f805eb9"
        assert cleanup_runner.removed == [expected, f"{expected}-egress"]
        interrupted_session = await store.get(AutomationSession, session.id)
        assert interrupted_session.status == AutomationSessionStatus.INTERRUPTED
        assert interrupted_session.failure_detail == (
            "Core restarted; detached runtime teardown requested"
        )
        [execution] = await store.list_entities(CommandExecution)
        assert execution.status == CommandExecutionStatus.INTERRUPTED

    (await scenario())


async def test_session_processes_load_only_that_sessions_records_oldest_first(tmp_path):
    """Listing one session's processes reads only that session's records.

    It paged through every CommandExecution Core holds (~12.7k on the live
    database) and filtered them in Python on each request.
    """

    from datetime import timedelta

    from sqlalchemy import event as orm_event

    from nebula.v3.database import EntityRow
    from nebula.v3.domain import utc_now

    manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
    policy = await manager.project_policy(engagement.id)

    async def session(owner_id: str) -> AutomationSession:
        return await store.create(
            AutomationSession(
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id=owner_id,
                runtime_image=IMAGE,
                runtime_digest="sha256:" + "a" * 64,
                runner_profile_id="runner",
                runner_profile_revision=1,
                policy_id=policy.id,
                policy_revision=policy.revision,
                status=AutomationSessionStatus.READY,
            )
        )

    listed = await session("listed")
    busy = await session("busy")
    started = utc_now()

    def execution(owner: AutomationSession, process_id: str, index: int):
        at = started + timedelta(seconds=index)
        return CommandExecution(
            id=manager._execution_id(process_id),
            engagement_id=owner.engagement_id,
            session_id=owner.id,
            process_id=process_id,
            command="true",
            command_sha256="0" * 64,
            runtime_digest="sha256:" + "a" * 64,
            policy_revision=policy.revision,
            created_at=at,
            updated_at=at,
        )

    async with store.transaction() as transaction:
        (
            await transaction.add_all(
                [
                    # Oldest first by creation, not by process id.
                    execution(listed, "listed-c", 0),
                    *(
                        execution(busy, f"busy-{index}", index)
                        for index in range(1, 1_201)
                    ),
                    execution(listed, "listed-a", 1_201),
                    execution(listed, "listed-b", 1_202),
                ]
            )
        )
    loaded: list[str] = []

    def count(target, _context):
        if target.kind == CommandExecution.entity_kind:
            loaded.append(target.id)

    orm_event.listen(EntityRow, "load", count)
    try:
        processes = await manager.list_processes(listed.id)
    finally:
        orm_event.remove(EntityRow, "load", count)

    assert [item.process_id for item in processes] == [
        "listed-c",
        "listed-a",
        "listed-b",
    ]
    assert all(isinstance(item, CommandExecution) for item in processes)
    assert len(loaded) == 3
    assert [item.process_id for item in (await manager.list_processes(busy.id))][
        :2
    ] == [
        "busy-1",
        "busy-2",
    ]
    with pytest.raises(NotFoundError):
        (await manager.list_processes("missing-session"))


async def test_historical_process_io_preserves_agent_ownership(tmp_path):
    async def scenario():
        manager, _store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="mission",
            owner_id="owning-mission",
            request=RunCommandRequest(command="printf done"),
        )
        await manager.close_session(result.session_id)

        with pytest.raises(AutomationPolicyDenied, match="unavailable"):
            await manager.process_io(
                result.process_id,
                ProcessIORequest(action="poll"),
                engagement_id=engagement.id,
                owner_id="another-mission",
            )
        historical = await manager.process_io(
            result.process_id,
            ProcessIORequest(action="poll"),
            engagement_id=engagement.id,
            owner_id="owning-mission",
        )
        assert historical.status == CommandExecutionStatus.COMPLETED

    (await scenario())


async def test_command_execution_does_not_walk_workspace(tmp_path, monkeypatch):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        monkeypatch.setattr(
            automation_runtime.os,
            "walk",
            lambda *_args, **_kwargs: pytest.fail("command execution walked workspace"),
        )

        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="api-workspace",
            request=RunCommandRequest(command="write-generated-file"),
        )

        assert (tmp_path / "workspaces" / engagement.id / "generated.txt").read_text(
            encoding="utf-8"
        ) == "generated"
        assert result.workspace_changes == []
        execution = await store.get(CommandExecution, result.execution_id)
        assert execution.workspace_changes == []

    (await scenario())


def test_command_request_defers_path_boundary_to_selected_backend_and_rejects_nul():
    assert RunCommandRequest(command="pwd", cwd="../outside").cwd == "../outside"
    with pytest.raises(ValidationError):
        RunCommandRequest(command="printf bad\0command")


async def test_binary_output_is_truncated_for_models_and_retained_as_raw_artifact(
    tmp_path, monkeypatch
):
    async def scenario():
        monkeypatch.setattr(automation_runtime, "MAX_CAPTURE_BYTES", 8)
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)

        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="binary-output",
            request=RunCommandRequest(command="binary-output"),
        )

        execution = await store.get(CommandExecution, result.execution_id)
        raw = await store.get_by_kind("artifacts", execution.stdout_artifact_id)
        assert result.output_truncated is True
        assert execution.observed_stdout_bytes > raw.size == 8
        assert raw.media_type == "application/octet-stream"
        assert artifacts.read(raw) == b"\x00\xffbinary"

    (await scenario())


async def test_network_boundary_prompts_once_and_enables_whole_project_scope(tmp_path):
    async def scenario():
        manager, store, _artifacts, engagement, sessions = await runtime(tmp_path)
        await on_boundary(manager, engagement.id)
        request = RunCommandRequest(
            command="curl https://example.test",
            network=AutomationNetworkMode.PROJECT_SCOPE,
        )
        with pytest.raises(CommandApprovalRequired) as required:
            await manager.run_command(
                engagement_id=engagement.id,
                owner_kind="mission",
                owner_id="mission-1",
                request=request,
            )
        approval = await store.update(
            Approval,
            required.value.approval.id,
            {
                "status": ApprovalStatus.APPROVED,
                "decided_by": "operator",
                "decided_at": utc_now(),
            },
            expected_revision=required.value.approval.revision,
        )
        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="mission",
            owner_id="mission-1",
            request=request,
            approval=approval,
        )
        again = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="mission",
            owner_id="mission-1",
            request=RunCommandRequest(
                command="curl https://second.example",
                network=AutomationNetworkMode.PROJECT_SCOPE,
            ),
        )

        assert result.network_granted is True
        assert again.network_granted is True
        assert sessions[0].enable_count == 1

    (await scenario())


async def test_never_policy_is_automatic_and_background_process_can_be_cancelled(
    tmp_path,
):
    async def scenario():
        manager, _store, _artifacts, engagement, sessions = await runtime(tmp_path)
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="api-1",
            request=RunCommandRequest(
                command="wait-forever",
                background=True,
                network=AutomationNetworkMode.PROJECT_SCOPE,
            ),
        )
        assert started.status == CommandExecutionStatus.RUNNING
        assert started.network_granted is True
        assert sessions[0].enable_count == 1

        polled = await manager.process_io(
            started.process_id,
            ProcessIORequest(action="write", input="continue\n"),
        )
        assert polled.status == CommandExecutionStatus.RUNNING
        assert sessions[0].processes[0].writes == [b"continue\n"]

        stopped = await manager.process_io(
            started.process_id, ProcessIORequest(action="terminate")
        )
        assert stopped.status == CommandExecutionStatus.CANCELLED

    (await scenario())


async def test_always_policy_consumes_one_exact_approval_per_command(tmp_path):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.ALWAYS,
                network_enabled=False,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        request = RunCommandRequest(command="git status")
        with pytest.raises(CommandApprovalRequired) as required:
            await manager.run_command(
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id="api-2",
                request=request,
            )
        approval = await store.update(
            Approval,
            required.value.approval.id,
            {
                "status": ApprovalStatus.APPROVED,
                "decided_by": "operator",
                "decided_at": utc_now(),
            },
            expected_revision=required.value.approval.revision,
        )
        await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="api-2",
            request=request,
            approval=approval,
        )
        with pytest.raises(CommandApprovalRequired):
            await manager.run_command(
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id="api-2",
                request=request,
            )

    (await scenario())


async def test_command_timeout_terminates_the_process_group(tmp_path):
    async def scenario():
        manager, store, _artifacts, engagement, sessions = await runtime(tmp_path)
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="timeout-command",
            request=RunCommandRequest(
                command="wait-forever", background=True, timeout_ms=1_000
            ),
        )

        await asyncio.sleep(1)
        for _ in range(100):
            result = await manager.process_io(
                started.process_id, ProcessIORequest(action="poll")
            )
            if result.status == CommandExecutionStatus.TIMED_OUT:
                break
            await asyncio.sleep(0.01)
        assert result.status == CommandExecutionStatus.TIMED_OUT
        execution = await store.get(CommandExecution, result.execution_id)
        assert execution.error == "command timed out"
        assert sessions[0].processes[0]._done.result() == -15

    (await scenario())


async def test_network_request_fails_closed_when_disabled_or_scope_is_url_only(
    tmp_path,
):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=False,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        request = RunCommandRequest(
            command="curl https://example.test",
            network=AutomationNetworkMode.PROJECT_SCOPE,
        )
        with pytest.raises(AutomationPolicyDenied, match="networking is disabled"):
            await manager.run_command(
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id="disabled-network",
                request=request,
            )

        current = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                # NEVER would bypass the scope, so check it with approvals on.
                approval_policy=AutomationApprovalPolicy.ON_BOUNDARY,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=current.revision,
            )
        )
        scope = await store.get(ScopePolicy, engagement.scope_policy_id)
        (
            await store.update(
                ScopePolicy,
                scope.id,
                {
                    "allowed_cidrs": [],
                    "allowed_domains": [],
                    "allowed_urls": ["https://example.test/only-this-path"],
                },
                expected_revision=scope.revision,
            )
        )
        with pytest.raises(AutomationPolicyDenied, match="URL-only scope"):
            await manager.run_command(
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id="url-only-network",
                request=request,
            )

    (await scenario())


async def test_cidr_only_scope_keeps_ports_on_cidr_rules(tmp_path):
    async def scenario():
        manager, _store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        await on_boundary(manager, engagement.id)
        launches = []

        async def launch(configuration):
            launches.append(configuration)
            return FakeSession(
                network_granted=configuration.network_granted,
                workspace=configuration.workspace,
            )

        manager.session_factory = launch
        await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="cidr-only",
            request=RunCommandRequest(command="pwd", network="none"),
        )

        assert len(launches) == 1
        assert launches[0].egress_domains == ()
        assert launches[0].egress_ports == ()
        assert [(rule.address, rule.ports) for rule in launches[0].egress_rules] == [
            ("203.0.113.0/24", [443])
        ]

    (await scenario())


async def test_domain_scope_resolver_is_readable_by_the_non_root_runtime(tmp_path):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        await on_boundary(manager, engagement.id)
        scope = await store.get(ScopePolicy, engagement.scope_policy_id)
        (
            await store.update(
                ScopePolicy,
                scope.id,
                {"allowed_cidrs": [], "allowed_domains": ["example.test"]},
                expected_revision=scope.revision,
            )
        )
        launches = []

        async def launch(configuration):
            launches.append(configuration)
            return FakeSession(
                network_granted=configuration.network_granted,
                workspace=configuration.workspace,
            )

        manager.session_factory = launch
        await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="domain-scope",
            request=RunCommandRequest(command="pwd", network="none"),
        )

        resolver = launches[0].resolv_conf
        assert resolver is not None
        assert resolver.stat().st_mode & 0o777 == 0o644
        assert resolver.read_text(encoding="ascii").startswith(
            "nameserver 127.0.0.53\n"
        )

    (await scenario())


async def test_selected_vpn_is_frozen_and_streamed_only_to_the_namespace_launch(
    tmp_path,
):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        manager.data_root = tmp_path / "core-data"
        manager.data_root.mkdir()
        credentials = CredentialStore()
        secret = credentials.create(
            CredentialCreateRequest(secret="client\ndev tun0\n", persistence="session")
        )
        vpn = await store.create(
            VpnProfile(
                name="Assessment VPN",
                filename="assessment.ovpn",
                remote_host="vpn.example.test",
                remote_port=1194,
                protocol="udp",
                fingerprint="f" * 64,
                secret_ref=secret.reference,
            )
        )
        manager.credential_store = credentials
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                vpn_profile_id=vpn.id,
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        launches = []

        async def launch(configuration):
            launches.append(configuration)
            return FakeSession(
                network_granted=configuration.network_granted,
                workspace=configuration.workspace,
            )

        manager.session_factory = launch
        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="vpn-session",
            request=RunCommandRequest(
                command="curl https://example.test", network="project_scope"
            ),
        )

        assert launches[0].vpn_config == "client\ndev tun0\n"
        assert launches[0].workspace.resolve() in launches[0].runner.workspace_roots
        assert tmp_path.resolve() not in launches[0].runner.workspace_roots
        session = await store.get(AutomationSession, result.session_id)
        assert (session.vpn_profile_id, session.vpn_profile_revision) == (
            vpn.id,
            vpn.revision,
        )
        assert "client" not in session.model_dump_json()

    (await scenario())


async def test_api_exposes_only_the_fixed_runtime_command_surface(tmp_path):
    manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
    app = create_app(
        store,
        artifact_store=artifacts,
        auth_token="runtime-test-token",
        automation_runtime=manager,
    )
    headers = {"Authorization": "Bearer runtime-test-token"}

    async with TestClient(app) as client:
        policy = await client.get(
            f"/api/v1/engagements/{engagement.id}/automation-policy",
            headers=headers,
        )
        assert policy.status_code == 200
        assert policy.json()["approval_policy"] == "never"

        command = await client.post(
            f"/api/v1/engagements/{engagement.id}/automation-sessions/api/"
            "api-session/commands",
            headers=headers,
            json={"command": "rg needle .", "network": "none"},
        )
        assert command.status_code == 200, command.text
        result = command.json()
        assert result["status"] == "completed"
        assert "rg needle" in result["stdout"]

        processes = await client.get(
            f"/api/v1/automation-sessions/{result['session_id']}/processes",
            headers=headers,
        )
        assert processes.status_code == 200
        assert [item["process_id"] for item in processes.json()] == [
            result["process_id"]
        ]

        paths = (await client.get("/openapi.json")).json()["paths"]
        assert not any(
            marker in path
            for path in paths
            for marker in ("tool-packs", "tool-catalog", "tool-assignment")
        )


async def test_api_saves_vpn_secret_outside_public_profile_and_selects_it(tmp_path):
    manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
    app = create_app(
        store,
        artifact_store=artifacts,
        auth_token="runtime-test-token",
        automation_runtime=manager,
    )
    headers = {"Authorization": "Bearer runtime-test-token"}
    config = """client
dev tun
proto udp
remote vpn.example.test 1194
remote-cert-tls server
ping-timer-rem
<ca>
certificate
</ca>
"""

    async with TestClient(app) as client:
        created = await client.post(
            "/api/v1/vpn-profiles",
            headers=headers,
            json={
                "name": "Assessment VPN",
                "filename": "assessment.ovpn",
                "config": config,
                "persistence": "session",
            },
        )
        assert created.status_code == 201, created.text
        profile = created.json()
        assert "secret_ref" not in profile
        assert "config" not in profile
        assert profile["available"] is True
        duplicate = await client.post(
            "/api/v1/vpn-profiles",
            headers=headers,
            json={
                "name": "Same VPN again",
                "filename": "again.ovpn",
                "config": config,
                "persistence": "session",
            },
        )
        assert duplicate.status_code == 409, duplicate.text
        assert (
            len((await client.get("/api/v1/vpn-profiles", headers=headers)).json()) == 1
        )

        current = (
            await client.get(
                f"/api/v1/engagements/{engagement.id}/automation-policy",
                headers=headers,
            )
        ).json()
        updated = await client.put(
            f"/api/v1/engagements/{engagement.id}/automation-policy",
            headers=headers,
            json={
                "approval_policy": "on_boundary",
                "network_enabled": True,
                "runner_profile_id": "runner",
                "vpn_profile_id": profile["id"],
                "max_timeout_ms": 30000,
                "expected_revision": current["revision"],
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["vpn_profile_id"] == profile["id"]

        blocked = await client.request(
            "DELETE",
            f"/api/v1/vpn-profiles/{profile['id']}",
            headers=headers,
            json={"expected_revision": profile["revision"]},
        )
        assert blocked.status_code == 409

        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=policy.approval_policy,
                network_enabled=policy.network_enabled,
                runner_profile_id=policy.runner_profile_id,
                vpn_profile_id=None,
                max_timeout_ms=policy.max_timeout_ms,
                expected_revision=policy.revision,
            )
        )
        session = await store.create(
            AutomationSession(
                engagement_id=engagement.id,
                owner_kind="chat",
                owner_id="synthetic",
                runtime_image="synthetic",
                runtime_digest="sha256:" + "a" * 64,
                runner_profile_id="runner",
                runner_profile_revision=1,
                policy_id=policy.id,
                policy_revision=policy.revision,
                vpn_profile_id=profile["id"],
                vpn_profile_revision=profile["revision"],
                status=AutomationSessionStatus.READY,
            )
        )
        worker = object.__new__(HostIntegrationEffects)
        worker.store = store
        in_use = await client.request(
            "DELETE",
            f"/api/v1/vpn-profiles/{profile['id']}",
            headers=headers,
            json={"expected_revision": profile["revision"]},
        )
        assert in_use.status_code == 409
        with pytest.raises(HTTPException, match="active command sessions"):
            await worker.refuse_vpn_use(profile["id"])
        # A session Core stopped under is over; it must not hold the profile.
        await store.update(
            AutomationSession,
            session.id,
            {"status": AutomationSessionStatus.INTERRUPTED},
            expected_revision=session.revision,
        )
        await worker.refuse_vpn_use(profile["id"])
        removed = await client.request(
            "DELETE",
            f"/api/v1/vpn-profiles/{profile['id']}",
            headers=headers,
            json={"expected_revision": profile["revision"]},
        )
        assert removed.status_code == 204
        assert (await client.get("/api/v1/vpn-profiles", headers=headers)).json() == []


async def test_project_vpn_selection_and_vault_secret_survive_core_restart(tmp_path):
    manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
    backend = DurableTestKeyring()
    credentials = CredentialStore(backend)
    app = create_app(
        store,
        artifact_store=artifacts,
        auth_token="runtime-test-token",
        automation_runtime=manager,
        credential_store=credentials,
    )
    headers = {"Authorization": "Bearer runtime-test-token"}
    config = """client
dev tun
proto udp
remote vpn.example.test 1194
remote-cert-tls server
auth-user-pass
<ca>
certificate
</ca>
"""

    async with TestClient(app) as client:
        profile = (
            await client.post(
                "/api/v1/vpn-profiles",
                headers=headers,
                json={
                    "name": "Persistent project VPN",
                    "filename": "project.ovpn",
                    "config": config,
                    "username": "project-user",
                    "password": "project-password",
                    "persistence": "vault",
                },
            )
        ).json()
        policy = (
            await client.get(
                f"/api/v1/engagements/{engagement.id}/automation-policy",
                headers=headers,
            )
        ).json()
        selected = await client.put(
            f"/api/v1/engagements/{engagement.id}/automation-policy",
            headers=headers,
            json={
                "approval_policy": policy["approval_policy"],
                "network_enabled": True,
                "runner_profile_id": policy["runner_profile_id"],
                "vpn_profile_id": profile["id"],
                "max_timeout_ms": policy["max_timeout_ms"],
                "expected_revision": policy["revision"],
            },
        )
        assert selected.status_code == 200, selected.text

    restarted_store = NebulaStore(tmp_path / "nebula.db")
    restarted_credentials = CredentialStore(backend)
    persisted_profile = await restarted_store.get(VpnProfile, profile["id"])
    persisted_policy = await restarted_store.get(
        AutomationProjectPolicy, selected.json()["id"]
    )

    assert persisted_policy.engagement_id == engagement.id
    assert persisted_policy.vpn_profile_id == persisted_profile.id
    assert restarted_credentials.status(persisted_profile.secret_ref).available is True
    assert (
        "project-user\nproject-password"
        in restarted_credentials.resolve(
            persisted_profile.secret_ref
        ).get_secret_value()
    )
    assert b"project-password" not in (tmp_path / "nebula.db").read_bytes()


async def test_default_mission_degrades_to_analysis_when_command_runtime_is_unprepared(
    tmp_path,
):
    manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
    manager.runtime_image = ""
    manager.runtime_digest = ""
    provider = await store.create(
        ProviderProfile(
            name="Local analysis model",
            provider_type="vllm",
            endpoint="http://127.0.0.1:9/v1",
            is_local=True,
            model_allowlist=["security-model"],
        )
    )
    app = create_app(
        store,
        artifact_store=artifacts,
        auth_token="runtime-test-token",
        automation_runtime=manager,
    )

    async with TestClient(app) as client:
        response = await client.post(
            "/api/v1/missions",
            headers={"Authorization": "Bearer runtime-test-token"},
            json={
                "engagement_id": engagement.id,
                "name": "Analysis without command runtime",
                "objective": "Review the bounded scope",
                "provider_id": provider.id,
                "model": "security-model",
            },
        )

    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["metadata"]["analysis_only"] is True
    assert payload["budget"]["max_duration_seconds"] is None
    assert payload["budget"]["max_tool_calls"] is None


async def _probed_mcp_server(store) -> McpServerProfile:
    return await store.create(
        McpServerProfile(
            name="lookup-service",
            transport=McpTransport.STREAMABLE_HTTP,
            url="http://127.0.0.1:9/mcp",
            enabled=True,
            capabilities=McpCapabilitySnapshot(
                tools=[
                    McpToolSnapshot(
                        name="lookup",
                        description="Look up one record",
                        input_schema={"type": "object", "properties": {}},
                        read_only=True,
                    )
                ],
                checked_at=utc_now(),
            ),
        )
    )


async def _tool_model(store) -> ProviderProfile:
    return await store.create(
        ProviderProfile(
            name="Local tool model",
            provider_type="vllm",
            endpoint="http://127.0.0.1:9/v1",
            is_local=True,
            model_allowlist=["security-model"],
            capability_verifications={
                "security-model": ProviderCapabilityVerification(
                    model="security-model",
                    status=ProviderVerificationStatus.VERIFIED,
                )
            },
        )
    )


@pytest.mark.parametrize("with_browser", [False, True], ids=["mcp", "mcp+browser"])
async def test_api_native_mcp_mission_starts_with_its_mcp_tools(tmp_path, with_browser):
    manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
    mcp = await _probed_mcp_server(store)
    mcp_tool = mcp_tool_runtime_name(mcp.id, "lookup")
    model = await _tool_model(store)
    payload = {
        "engagement_id": engagement.id,
        "name": "Look up the record",
        "objective": "Look up the record in the selected service",
        "provider_id": model.id,
        "model": "security-model",
        "mcp_server_ids": [mcp.id],
        "max_tool_calls": 4,
        "scheduled_for": (utc_now() + timedelta(days=1)).isoformat(),
    }
    if with_browser:
        identity = await store.create(
            BrowserIdentity(engagement_id=engagement.id, name="Research")
        )
        session = await store.create(
            BrowserSession(
                engagement_id=engagement.id,
                identity_id=identity.id,
                name="Browser session",
                runtime_kind="agent_security",
            )
        )
        payload["browser_autonomy"] = {
            "session_id": session.id,
            "targets": ["https://203.0.113.10/"],
            "allowed_risk_classes": ["passive"],
            "max_commands": 4,
        }
    app = create_app(
        store,
        artifact_store=artifacts,
        auth_token="runtime-test-token",
        automation_runtime=manager,
        tool_platform=RuntimePlatform(
            store=store, artifact_store=artifacts, data_root=tmp_path / "platform"
        ),
        mission_checkpoint_path=tmp_path / "mcp-mission-checkpoints.db",
    )

    async with TestClient(app) as client:
        response = await client.post(
            "/api/v1/missions",
            headers={"Authorization": "Bearer runtime-test-token"},
            json=payload,
        )
        assert response.status_code == 202, response.text
        queued = response.json()
        assert queued["status"] == "queued"
        assert queued["metadata"]["mcp_tool_names"] == [mcp_tool]
        assert queued["runtime_snapshot"]["mcp_server_ids"] == [mcp.id]

        # The queued run builds the same frozen components when it executes.
        service = app.state.mission_service
        run = await store.get(AgentRun, queued["id"])
        components = await service._components(run, service.provider_factory(model))
        assert mcp_tool in components.context["tool_names"]
        if with_browser:
            assert set(AUTONOMOUS_BROWSER_TOOLS) <= set(
                components.context["tool_names"]
            )


async def test_api_runtime_lifecycle_uses_registered_diagnostics_feature(tmp_path):
    manager, store, artifacts, _engagement, _sessions = await runtime(tmp_path)
    diagnostics = DiagnosticManager(
        tmp_path / "diagnostics", level_override="debug", watch_settings=False
    )
    app = create_app(
        store,
        artifact_store=artifacts,
        auth_token="runtime-test-token",
        automation_runtime=manager,
        diagnostic_manager=diagnostics,
    )

    try:
        async with TestClient(app) as client:
            response = await client.get(
                "/api/v1/automation/runtime",
                headers={"Authorization": "Bearer runtime-test-token"},
            )
            assert response.status_code == 200
    finally:
        diagnostics.close()

    runtime_events = (diagnostics.log_dir / "runtime.log").read_text(encoding="utf-8")
    assert "runtime.runtime.started" in runtime_events
    assert "runtime.runtime.stopped" in runtime_events
    assert "runtime.managed-browser-host.stopped" in runtime_events


async def test_runtime_info_is_not_ready_before_kali_image_preparation(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    (
        await store.create(
            RunnerProfile(
                id="runner",
                name="Docker",
                runtime=RunnerRuntime.DOCKER,
                executable="/usr/bin/docker",
                platform="linux/amd64",
                isolation=RunnerIsolation.ROOTLESS,
                healthy=True,
            )
        )
    )

    async def resolve_runtime(_engagement_id: str):
        raise AssertionError("runtime_info must not prepare the image")

    manager = AutomationRuntimeManager(
        store=store,
        artifact_store=artifacts,
        data_root=tmp_path,
        workspace_resolver=lambda _engagement_id: tmp_path / "workspace",
        runtime_resolver=resolve_runtime,
        cached_runtime_provider=lambda: None,
    )

    info = await manager.runtime_info()

    assert info.configured is True
    assert info.ready is False
    assert info.image is None
    assert info.digest is None
    assert info.runner_profile_id == "runner"
    assert info.detail == "the existing Kali headless runtime has not been prepared"


async def test_a_lost_kali_image_is_not_ready_and_starts_no_session(
    tmp_path, monkeypatch
):
    """The saved record alone must never stand in for the image (issue 1700)."""

    manager, _store, _artifacts, engagement, sessions = await runtime(tmp_path)
    profile = (await manager.store.list_entities(RunnerProfile, limit=1))[0]
    digest = "sha256:" + "d" * 64
    manager.cached_runtime_provider = lambda: {
        "image": digest,
        "digest": digest,
        "inventory": [],
        "runner_profile_id": profile.id,
        "runner_profile_revision": profile.revision,
    }
    present = False

    async def available(_runner):
        return True, "healthy"

    async def image_present(_runner, _reference):
        return present, "image not known"

    monkeypatch.setattr(
        automation_runtime.ContainerSandboxRunner, "available", available
    )
    monkeypatch.setattr(
        automation_runtime.ContainerSandboxRunner, "image_present", image_present
    )
    info = await manager.runtime_info()
    assert not info.ready and "no longer in container storage" in info.detail
    owner = dict(engagement_id=engagement.id, owner_kind="mission", owner_id="m")
    with pytest.raises(
        automation_runtime.AutomationRuntimeUnavailable,
        match="prepare the runtime again",
    ):
        await manager.session(**owner)
    present = True
    assert (await manager.runtime_info()).ready
    assert (await manager.session(**owner)).runtime_digest == digest


async def test_an_open_project_uses_an_image_prepared_after_its_worker_started(
    tmp_path,
):
    """Its worker must not refuse commands until Core restarts (issue 1700)."""

    manager, _store, _artifacts, engagement, _sessions = await runtime(tmp_path)
    manager.runtime_image = manager.runtime_digest = ""
    saved = None
    manager.cached_runtime_provider = lambda: saved
    assert await manager.project_runtime_digest(engagement.id) == ""
    digest = "sha256:" + "d" * 64
    saved = {"image": digest, "digest": digest, "inventory": []}
    assert await manager.project_runtime_digest(engagement.id) == digest
    saved = None
    assert await manager.project_runtime_digest(engagement.id) == digest


async def test_runtime_output_artifacts_are_owner_scoped_searchable_and_bounded(
    tmp_path,
):
    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        call = await store.create(
            ToolCall(
                id="command-call",
                engagement_id=engagement.id,
                run_id="mission-owner",
                origin=ToolCallOrigin.MISSION,
                tool_name="run_command",
                status=ToolCallStatus.RUNNING,
                risk_class=RiskClass.WORKSPACE_WRITE,
            )
        )
        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="mission",
            owner_id="mission-owner",
            request=RunCommandRequest(command="rg unique-needle ."),
            tool_call_id=call.id,
        )
        service = ToolOutputService(store, artifacts)
        process_receipt = await AutomationBroker(
            manager=manager,
            store=store,
            output_service=service,
        )._receipt("process-io-call", PROCESS_IO_NAME, result)
        assert process_receipt.tool_call_id == call.id

        search = await service.search(
            engagement_id=engagement.id,
            owner_id="mission-owner",
            tool_call_id=call.id,
            query="unique-needle",
        )
        assert search["matches"]
        assert "untrusted_data" not in search
        read = await service.read(
            engagement_id=engagement.id,
            owner_id="mission-owner",
            artifact_id=result.stdout_artifact_id,
        )
        assert "unique-needle" in json.dumps(read)
        assert len(json.dumps(read).encode()) <= 8 * 1024
        with pytest.raises(ToolOutputAccessError):
            (
                await service.search(
                    engagement_id=engagement.id,
                    owner_id="another-mission",
                    tool_call_id=call.id,
                    query="unique-needle",
                )
            )
        with pytest.raises(ToolOutputQueryError, match="regular-expression"):
            (
                await ToolOutputService(
                    store, artifacts, regex_deadline_seconds=0
                ).search(
                    engagement_id=engagement.id,
                    owner_id="mission-owner",
                    tool_call_id=call.id,
                    query="(a+)+$",
                    mode="regex",
                )
            )

    (await scenario())


async def _searchable_tool_call(store, artifacts, engagement, *, call_id, body):
    call = await store.create(
        ToolCall(
            id=call_id,
            engagement_id=engagement.id,
            run_id="mission-owner",
            origin=ToolCallOrigin.MISSION,
            tool_name="run_command",
            status=ToolCallStatus.RUNNING,
            risk_class=RiskClass.WORKSPACE_WRITE,
        )
    )
    (
        await store.create(
            artifacts.put_bytes(
                body,
                engagement_id=engagement.id,
                filename=f"{call_id}.stdout",
                media_type="text/plain",
                metadata={
                    "tool_call_id": call.id,
                    "kind": "stdout",
                    "searchable": True,
                },
            )
        )
    )
    return call


async def test_tool_output_search_budget_is_separate_from_the_regex_guard(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Large output"))
    # About 3 MB of scan output with the needle on the last line: a literal
    # search must finish instead of tripping over the 0.25 s regex guard.
    body = b"ordinary scan output line with some padding text\n" * 60_000
    call = await _searchable_tool_call(
        store,
        artifacts,
        engagement,
        call_id="scan-call",
        body=body + b"admin found here\n",
    )

    result = await ToolOutputService(store, artifacts).search(
        engagement_id=engagement.id,
        owner_id="mission-owner",
        tool_call_id=call.id,
        query="admin",
    )

    assert [item["line"] for item in result["matches"]] == [60_001]
    assert result["truncated"] is False
    assert result["continuation_cursor"] is None
    assert result["reason"] is None


async def test_tool_output_search_reads_all_of_a_long_line(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Minified output"))
    call = await _searchable_tool_call(
        store,
        artifacts,
        engagement,
        call_id="long-line",
        body=b"x" * 96_000 + b" admin found here " + b"y" * 1000 + b"\n",
    )
    service = ToolOutputService(store, artifacts)
    asked = {
        "engagement_id": engagement.id,
        "owner_id": "mission-owner",
        "tool_call_id": call.id,
        "query": "admin",
    }

    result = await service.search(**asked)
    assert "admin found here" in result["matches"][0]["context"][-1]["text"]
    assert "warnings" not in result

    monkeypatch.setattr("nebula.v3.tool_results.MAX_SEARCH_LINE_BYTES", 1000)
    result = await service.search(**asked)
    assert result["matches"] == []
    assert "searched only in its first" in result["warnings"][0]


async def test_tool_output_search_reports_budget_exhaustion_with_a_resumable_cursor(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Paged output"))
    call = await _searchable_tool_call(
        store,
        artifacts,
        engagement,
        call_id="paged-call",
        body=b"".join(f"needle {number}\n".encode() for number in range(1, 401)),
    )
    # Every clock read advances one millisecond, so each page examines about
    # twenty lines before the budget fires with matches still pending context.
    ticks = itertools.count()
    monkeypatch.setattr(tool_results, "monotonic", lambda: next(ticks) * 0.001)
    service = ToolOutputService(store, artifacts, search_seconds=0.02)

    pages = []
    cursor = None
    for _ in range(200):
        page = await service.search(
            engagement_id=engagement.id,
            owner_id="mission-owner",
            tool_call_id=call.id,
            query="needle",
            context_lines=2,
            match_limit=100,
            cursor=cursor,
        )
        pages.append(page)
        if not page["truncated"]:
            break
        assert "time budget" in page["reason"]
        assert page["continuation_cursor"]
        cursor = page["continuation_cursor"]
    else:
        pytest.fail("the search never completed")

    assert len(pages) > 1
    assert pages[-1]["reason"] is None
    reported = [item["line"] for page in pages for item in page["matches"]]
    assert reported == list(range(1, 401))
    for page in pages:
        for item in page["matches"]:
            if 3 <= item["line"] <= 398:
                assert [line["line"] for line in item["context"]] == list(
                    range(item["line"] - 2, item["line"] + 3)
                )


async def test_tool_output_search_rejects_a_cursor_that_no_longer_resolves(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Cursor reuse"))
    first = await _searchable_tool_call(
        store, artifacts, engagement, call_id="first-call", body=b"needle\nneedle\n"
    )
    second = await _searchable_tool_call(
        store, artifacts, engagement, call_id="second-call", body=b"needle\n"
    )
    service = ToolOutputService(store, artifacts)
    page = await service.search(
        engagement_id=engagement.id,
        owner_id="mission-owner",
        tool_call_id=first.id,
        query="needle",
        match_limit=1,
    )
    assert page["truncated"] is True

    with pytest.raises(ToolOutputQueryError, match="continuation cursor"):
        (
            await service.search(
                engagement_id=engagement.id,
                owner_id="mission-owner",
                tool_call_id=second.id,
                query="needle",
                cursor=page["continuation_cursor"],
            )
        )


async def test_tool_output_read_resumes_within_utf8_line_and_redacts_every_page(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Long artifact line"))
    secret = "Bearer abcdefghijklmnopqrstuvwxyz123456"
    long_line = "α🛰" * 10_000 + secret + "é" * 4_000
    body = ("head\n" * 5 + long_line + "\ntail\n").encode("utf-8")
    assert 68_000 < len(body) < 75_000
    call = await _searchable_tool_call(
        store, artifacts, engagement, call_id="long-line", body=body
    )
    (artifact,) = await store.list_tool_call_artifacts(engagement.id, call.id)
    service = ToolOutputService(store, artifacts)
    page = await service.read(
        engagement_id=engagement.id,
        owner_id="mission-owner",
        artifact_id=artifact.id,
        starting_line=6,
        line_count=1,
    )
    chunks = []
    pages = 0
    while True:
        pages += 1
        assert tool_results.model_result_bytes(page) <= 8 * 1024
        assert secret not in json.dumps(page)
        if page["lines"][0]["line"] == 7:
            assert page["lines"] == [{"line": 7, "text": "tail"}]
            break
        assert page["lines"][0]["line"] == 6
        chunks.append(page["lines"][0]["text"])
        cursor = page["continuation_cursor"]
        assert cursor is not None
        with pytest.raises(ToolOutputAccessError):
            (
                await service.read(
                    engagement_id=engagement.id,
                    owner_id="unauthorized",
                    artifact_id=artifact.id,
                    continuation_cursor=cursor,
                )
            )
        page = await service.read(
            engagement_id=engagement.id,
            owner_id="mission-owner",
            artifact_id=artifact.id,
            continuation_cursor=cursor,
            line_count=1,
        )
    assert pages > 8
    assert "".join(chunks) == tool_results.redacted_display(long_line)
    assert "Bearer [REDACTED]" in "".join(chunks)


def test_legacy_results_without_a_recorded_status_are_not_replayed_as_failed():
    for payload in ({}, {"detail": "connection refused"}):
        result = sanitize_model_history_result(
            payload, tool_call_id="legacy-call", tool_name="run_command"
        )
        assert result["schema"] == "nebula.tool-result/v2"
        assert result["status"] == "completed"
        assert result["incomplete"] is True
    denied = sanitize_model_history_result(
        {"status": "denied", "detail": "blocked by scope", "rule": "scope"},
        tool_call_id="legacy-call",
        tool_name="run_command",
    )
    assert denied == {
        "status": "denied",
        "detail": "blocked by scope",
        "rule": "scope",
    }


def test_workspace_retrieval_is_bounded_and_rejects_symlink_escape(tmp_path):
    workspace = tmp_path / "retrieval-workspace"
    workspace.mkdir()
    (workspace / "huge.txt").write_text("X" * 100_000 + "\nnext\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (workspace / "link").symlink_to(outside)
    service = WorkspaceOutputService(workspace)

    result = service.read(path="huge.txt", line_count=200)
    assert len(json.dumps(result).encode()) <= 8 * 1024
    assert result["lines"][0]["line_truncated"] is True
    with pytest.raises(ToolOutputAccessError):
        service.read(path="link")
    with pytest.raises(ToolOutputAccessError):
        service.read(path="../outside.txt")


def test_historical_raw_tool_output_fails_closed_to_a_receipt():
    result = sanitize_model_history_result(
        {
            "stdout": "raw historical output must stay out of context",
            "stderr": "",
            "exit_code": 0,
        },
        tool_call_id="historical-call",
        tool_name="run_command",
    )

    assert result["schema"] == "nebula.tool-result/v2"
    assert result["incomplete"] is True
    assert "raw historical output" not in json.dumps(result)


async def test_host_mode_requires_consent_and_reads_external_folder_without_docker(
    tmp_path,
    monkeypatch,
):
    async def scenario():
        manager, store, _, engagement, containers = await runtime(tmp_path)
        monkeypatch.setenv("NEBULA_TEMP_UNMANAGED_COMMAND_PROJECT_IDS", engagement.id)
        policy = await manager.project_policy(engagement.id)
        update = dict(
            approval_policy=AutomationApprovalPolicy.NEVER,
            network_enabled=False,
            runner_profile_id=None,
            max_timeout_ms=3000,
            execution_mode="host",
        )
        with pytest.raises(AutomationPolicyDenied, match="Acknowledge"):
            (await manager.update_project_policy(engagement.id, **update))
        (
            await manager.update_project_policy(
                engagement.id, **update, host_access_acknowledged=True
            )
        )
        manager.runtime_image = ""
        manager.runtime_digest = ""
        assert (await manager.runtime_info(engagement_id=engagement.id)).ready
        backup = tmp_path / "backup"
        backup.mkdir()
        (backup / "marker.txt").write_text("HOST_BACKUP_MARKER")
        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="host-test",
            request=RunCommandRequest(command="cat marker.txt", cwd=str(backup)),
        )
        assert result.exit_code == 0
        execution = await store.get(CommandExecution, result.execution_id)
        assert execution.network == AutomationNetworkMode.HOST
        assert execution.metadata["execution_mode"] == "host"
        assert result.session_id
        assert containers == []
        # A mode change closes the host session; it is never reused for Docker.
        (
            await manager.update_project_policy(
                engagement.id, **{**update, "execution_mode": "docker"}
            )
        )
        with pytest.raises(
            automation_runtime.AutomationRuntimeUnavailable, match="Kali headless"
        ):
            await manager.session(
                engagement_id=engagement.id, owner_kind="chat", owner_id="host-test"
            )
        assert result.session_id not in manager._sessions
        assert policy.execution_mode == "docker"

    (await scenario())


async def test_temporary_host_override_accepts_chat_origin_harness_only(
    tmp_path, monkeypatch
):
    manager, store, artifacts, engagement, _containers = await runtime(tmp_path)
    monkeypatch.setenv("NEBULA_TEMP_UNMANAGED_COMMAND_PROJECT_IDS", engagement.id)
    await manager.update_project_policy(
        engagement.id,
        approval_policy=AutomationApprovalPolicy.NEVER,
        network_enabled=False,
        runner_profile_id=None,
        max_timeout_ms=3000,
        execution_mode="host",
        host_access_acknowledged=True,
    )
    await create_tool_chat(store, engagement)
    invocation = tool_invocation(
        engagement,
        tmp_path / "workspaces" / engagement.id,
        "run_command",
        {"command": "printf harness-ready"},
        1,
    ).model_copy(
        update={"runtime_session_kind": "harness", "runtime_session_id": "harness-1"}
    )
    broker = AutomationBroker(
        manager=manager,
        store=store,
        output_service=ToolOutputService(store, artifacts),
        execution_mode="host",
    )
    result = await broker.execute(
        invocation, await store.get(ScopePolicy, f"scope:{engagement.id}")
    )
    assert result.receipt is not None
    assert result.receipt.status.value == "completed"
    assert "harness-ready" in result.receipt.output_preview[0].text
    with pytest.raises(MemoryEnforcementUnavailable, match="Host commands"):
        await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="harness",
            owner_id="harness-1",
            request=RunCommandRequest(command="printf mission-must-not-run"),
        )


async def test_temporary_host_chat_command_on_disposable_lan_core(
    tmp_path, monkeypatch
):
    manager, store, artifacts, engagement, _containers = await runtime(tmp_path)
    monkeypatch.setenv("NEBULA_TEMP_UNMANAGED_COMMAND_PROJECT_IDS", engagement.id)
    await manager.update_project_policy(
        engagement.id,
        approval_policy=AutomationApprovalPolicy.NEVER,
        network_enabled=True,
        runner_profile_id=None,
        max_timeout_ms=3000,
        execution_mode="host",
        host_access_acknowledged=True,
    )
    app = create_app(
        store,
        artifact_store=artifacts,
        auth_token="synthetic-lan-token",
        automation_runtime=manager,
    )
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))
        address = route.getsockname()[0]
    assert not address.startswith("127.")
    listener = socket.socket()
    listener.bind((address, 0))
    listener.listen()
    origin = f"http://{address}:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        path = (
            f"/api/v1/engagements/{engagement.id}"
            "/automation-sessions/chat/synthetic/commands"
        )
        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            denied = await client.post(path, json={"command": "printf ready"})
            assert denied.status_code == 401
            result = await client.post(
                path,
                headers={"Authorization": "Bearer synthetic-lan-token"},
                json={"command": "printf ready"},
            )
            assert result.status_code == 200, result.text
            assert result.json()["stdout"] == "ready"
        print(f"disposable LAN Core: {origin}, authenticated Host command succeeded")
    finally:
        server.should_exit = True
        await task


async def test_new_project_defaults_to_host_pending_consent_and_legacy_project_keeps_docker(
    tmp_path,
):
    async def scenario():
        manager, store, _, legacy_project, containers = await runtime(tmp_path)
        assert (
            await manager.project_policy(legacy_project.id)
        ).execution_mode == "docker"

        created = await create_engagement_with_default_scope(
            store, Engagement(name="New Host project")
        )
        policy = await manager.project_policy(created.id)
        assert policy.execution_mode == "host"
        assert policy.host_access_acknowledged is False
        assert not (await manager.runtime_info(engagement_id=created.id)).ready
        (
            await manager.update_project_policy(
                created.id,
                execution_mode="host",
                host_access_acknowledged=True,
                approval_policy=policy.approval_policy,
                network_enabled=policy.network_enabled,
                runner_profile_id=policy.runner_profile_id,
                vpn_profile_id=policy.vpn_profile_id,
                max_timeout_ms=policy.max_timeout_ms,
                expected_revision=policy.revision,
            )
        )
        manager.runtime_image = ""
        manager.runtime_digest = ""
        assert (await manager.runtime_info(engagement_id=created.id)).ready
        session = await manager.session(
            engagement_id=created.id, owner_kind="api", owner_id="default-host"
        )
        assert session.execution_mode == "host"
        assert containers == []
        await manager.close_session(session.id)

    (await scenario())


async def test_docker_mode_rejects_host_paths_and_host_network_requests(tmp_path):
    async def scenario():
        manager, _, _, engagement, _ = await runtime(tmp_path)
        for request in [
            RunCommandRequest(command="pwd", cwd="/tmp"),
            RunCommandRequest(command="pwd", cwd="../outside"),
            RunCommandRequest(command="pwd", network="host"),
        ]:
            with pytest.raises(AutomationPolicyDenied):
                await manager.run_command(
                    engagement_id=engagement.id,
                    owner_kind="api",
                    owner_id="docker-test",
                    request=request,
                )
        session = await manager.session(
            engagement_id=engagement.id, owner_kind="api", owner_id="docker-test"
        )
        await manager.close_session(session.id)

    (await scenario())


async def test_host_command_timeout_and_exact_approval_are_enforced(tmp_path):
    async def scenario():
        manager, store, _, engagement, _ = await runtime(tmp_path)
        (
            await manager.update_project_policy(
                engagement.id,
                execution_mode="host",
                host_access_acknowledged=True,
                approval_policy=AutomationApprovalPolicy.ALWAYS,
                network_enabled=False,
                runner_profile_id=None,
                max_timeout_ms=1000,
            )
        )
        request = RunCommandRequest(command="sleep 30", background=True)
        with pytest.raises(CommandApprovalRequired) as pending:
            await manager.run_command(
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id="host-timeout",
                request=request,
            )
        approval = pending.value.approval
        assert "host filesystem" in approval.expected_effects[0]
        approval = await store.update(
            Approval,
            approval.id,
            {
                "status": "approved",
                "decided_by": "test-operator",
                "decided_at": utc_now(),
            },
            expected_revision=approval.revision,
        )
        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="host-timeout",
            request=request,
            approval=approval,
        )
        for _ in range(30):
            result = await manager.process_io(
                result.process_id,
                ProcessIORequest(),
                engagement_id=engagement.id,
                owner_id="host-timeout",
            )
            if result.status == CommandExecutionStatus.TIMED_OUT:
                break
            await asyncio.sleep(0.1)
        assert result.status == CommandExecutionStatus.TIMED_OUT
        await manager.close_session(result.session_id)

    (await scenario())


async def test_cancelled_foreground_command_stops_its_process(tmp_path):
    """Stop cancels the caller of a foreground command; the command stops too.

    Cancelling the wait used to cancel finalization as well, which also
    disarmed the timeout, so the process ran on with nobody reading it.
    """

    async def scenario():
        manager, store, _, engagement, _ = await runtime(tmp_path)
        (
            await manager.update_project_policy(
                engagement.id,
                execution_mode="host",
                host_access_acknowledged=True,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=False,
                runner_profile_id=None,
                max_timeout_ms=60_000,
            )
        )
        marker = tmp_path / "command-finished"
        command = asyncio.create_task(
            manager.run_command(
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id="host-cancel",
                request=RunCommandRequest(command=f"sleep 1; touch {marker}"),
            )
        )
        for _ in range(200):
            if await store.list_entities(CommandExecution):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        (execution,) = await store.list_entities(CommandExecution)
        for _ in range(200):
            execution = await store.get(CommandExecution, execution.id)
            if execution.status != CommandExecutionStatus.RUNNING:
                break
            await asyncio.sleep(0.01)
        assert execution.status == CommandExecutionStatus.CANCELLED
        await asyncio.sleep(1.5)
        assert not marker.exists()
        await manager.close_session(execution.session_id)

    (await scenario())


async def test_host_scope_expiry_closes_running_commands(tmp_path):
    import time
    from datetime import timedelta

    async def scenario():
        manager, store, _, engagement, _ = await runtime(tmp_path)
        scope = await store.get(ScopePolicy, engagement.scope_policy_id)
        not_after = utc_now() + timedelta(seconds=0.5)
        (
            await store.update(
                ScopePolicy,
                scope.id,
                {"not_after": not_after},
                expected_revision=scope.revision,
            )
        )
        (
            await manager.update_project_policy(
                engagement.id,
                execution_mode="host",
                host_access_acknowledged=True,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=False,
                runner_profile_id=None,
                max_timeout_ms=5000,
            )
        )
        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="api",
            owner_id="expiring-host",
            request=RunCommandRequest(command="sleep 30", background=True),
        )
        # The boundary kills the process at once, but the session reads
        # closed only after the command's output is stored, which takes
        # longer on a loaded host. Wait for that, well inside the 30 seconds
        # the command would otherwise run.
        deadline = time.monotonic() + 10
        while (
            await store.get(AutomationSession, result.session_id)
        ).status != AutomationSessionStatus.CLOSED and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        session = await store.get(AutomationSession, result.session_id)
        execution = await store.get(CommandExecution, result.execution_id)
        assert session.status == AutomationSessionStatus.CLOSED
        assert execution.status == CommandExecutionStatus.CANCELLED
        # Closed by the scope boundary, not before it.
        assert execution.completed_at >= not_after
        assert session.completed_at >= not_after
        await manager.shutdown()

    (await scenario())


async def test_unreadable_command_receipt_preserves_exit_and_partial_artifacts(
    tmp_path,
):
    from types import SimpleNamespace

    manager, store, artifacts, engagement, _ = await runtime(tmp_path)
    out = await store.create(
        artifacts.put_bytes(
            b"useful result\n", engagement_id=engagement.id, filename="stdout"
        )
    )
    err = await store.create(
        artifacts.put_bytes(
            b"rg: private.txt: Permission denied (os error 13)\n",
            engagement_id=engagement.id,
            filename="stderr",
        )
    )
    execution = await store.create(
        CommandExecution(
            engagement_id=engagement.id,
            session_id="session",
            process_id="process",
            command="synthetic fixture only",
            command_sha256="a" * 64,
            runtime_digest="sha256:" + "b" * 64,
            policy_revision=1,
            status=CommandExecutionStatus.FAILED,
            exit_code=2,
            stdout_artifact_id=out.id,
            stderr_artifact_id=err.id,
            observed_stdout_bytes=out.size,
            observed_stderr_bytes=err.size,
        )
    )
    receipt = await AutomationBroker(
        manager=manager, store=store, output_service=ToolOutputService(store, artifacts)
    )._receipt("call", "run_command", SimpleNamespace(execution_id=execution.id))
    assert receipt.exit_code == 2
    assert receipt.status.value == "failed" and receipt.incomplete
    assert "unreadable" in receipt.summary and "workspace.search" in receipt.summary
    assert {ref.artifact_id for ref in receipt.artifacts} == {out.id, err.id}
    with artifacts.open(out) as stream:
        assert stream.read() == b"useful result\n"


async def test_small_command_output_is_redacted_in_receipt_without_extra_read(tmp_path):
    from types import SimpleNamespace

    manager, store, artifacts, engagement, _ = await runtime(tmp_path)
    raw = b"result: ready\nBearer abcdefghijklmnop123456\n"
    out = await store.create(
        artifacts.put_bytes(
            raw,
            engagement_id=engagement.id,
            filename="stdout",
            media_type="text/plain",
        )
    )
    execution = await store.create(
        CommandExecution(
            engagement_id=engagement.id,
            session_id="session",
            process_id="process",
            command="synthetic fixture only",
            command_sha256="a" * 64,
            runtime_digest="sha256:" + "b" * 64,
            policy_revision=1,
            status=CommandExecutionStatus.COMPLETED,
            exit_code=0,
            stdout_artifact_id=out.id,
            observed_stdout_bytes=out.size,
        )
    )
    receipt = await AutomationBroker(
        manager=manager, store=store, output_service=ToolOutputService(store, artifacts)
    )._receipt("call", "run_command", SimpleNamespace(execution_id=execution.id))
    assert receipt.output_preview[0].artifact_id == out.id
    assert receipt.output_preview[0].text == "result: ready\nBearer [REDACTED]\n"
    assert receipt.next_actions == []
    with artifacts.open(out) as stream:
        assert stream.read() == raw


async def test_large_or_truncated_command_output_stays_artifact_only(tmp_path):
    from types import SimpleNamespace

    manager, store, artifacts, engagement, _ = await runtime(tmp_path)
    out = await store.create(
        artifacts.put_bytes(b"x" * 4097, engagement_id=engagement.id, filename="stdout")
    )
    execution = await store.create(
        CommandExecution(
            engagement_id=engagement.id,
            session_id="session",
            process_id="process",
            command="synthetic fixture only",
            command_sha256="a" * 64,
            runtime_digest="sha256:" + "b" * 64,
            policy_revision=1,
            status=CommandExecutionStatus.COMPLETED,
            exit_code=0,
            stdout_artifact_id=out.id,
            observed_stdout_bytes=out.size,
        )
    )
    broker = AutomationBroker(
        manager=manager, store=store, output_service=ToolOutputService(store, artifacts)
    )
    receipt = await broker._receipt(
        "call", "run_command", SimpleNamespace(execution_id=execution.id)
    )
    assert receipt.output_preview == []
    assert "tool_output.read" in receipt.next_actions
    truncated = await store.update(
        CommandExecution,
        execution.id,
        {"stdout_truncated": True},
        expected_revision=execution.revision,
    )
    assert (
        await broker._receipt(
            "call", "run_command", SimpleNamespace(execution_id=truncated.id)
        )
    ).output_preview == []


async def test_large_text_command_output_gets_a_partial_preview(tmp_path):
    from types import SimpleNamespace

    from nebula.v3.tool_results import MAX_EXCERPT_BYTES, model_result_bytes

    manager, store, artifacts, engagement, _ = await runtime(tmp_path)
    raw = b"".join(b"row %05d ok\n" % n for n in range(1, 5_001)) + (
        b"done: token=abcdefghijklmnop\n"
    )
    out = await store.create(
        artifacts.put_bytes(
            raw,
            engagement_id=engagement.id,
            filename="stdout",
            media_type="text/plain",
        )
    )
    execution = await store.create(
        CommandExecution(
            engagement_id=engagement.id,
            session_id="session",
            process_id="process",
            command="synthetic fixture only",
            command_sha256="a" * 64,
            runtime_digest="sha256:" + "b" * 64,
            policy_revision=1,
            status=CommandExecutionStatus.COMPLETED,
            exit_code=0,
            stdout_artifact_id=out.id,
            observed_stdout_bytes=out.size,
        )
    )
    receipt = await AutomationBroker(
        manager=manager, store=store, output_service=ToolOutputService(store, artifacts)
    )._receipt("call", "run_command", SimpleNamespace(execution_id=execution.id))

    (preview,) = receipt.output_preview
    assert preview.artifact_id == out.id and preview.partial
    assert preview.text.startswith("row 00001 ok\n")
    # ``token=`` labels are research output, not obvious secrets.
    assert preview.text.endswith("done: token=abcdefghijklmnop\n")
    assert preview.total_lines == 5_001
    assert preview.omitted is not None and preview.omitted.start_line > 1
    assert "tool_output.read" in receipt.next_actions
    assert receipt.warnings == ["Process output is available through artifact tools."]
    assert model_result_bytes(receipt.as_model_result()) <= MAX_EXCERPT_BYTES


async def test_capture_directory_is_removed_once_output_is_delivered(tmp_path):
    async def scenario():
        manager, _store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        result = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="capture-cleanup",
            request=RunCommandRequest(command="echo hi", cwd="."),
        )
        assert result.status == CommandExecutionStatus.COMPLETED
        assert "command=echo hi" in result.stdout
        assert list(manager.capture_root.glob(f"{result.process_id}-*")) == []
        await manager.close_session(result.session_id)
        assert list(manager.capture_root.glob(f"{result.process_id}-*")) == []

    (await scenario())


async def test_startup_sweeps_only_captures_whose_launcher_has_ended(
    tmp_path, monkeypatch
):
    import os
    import subprocess
    import sys
    from uuid import uuid4

    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(
            tmp_path / "a"
        )
        # Another project's worker: its own rows, the same captures root.
        other, *_rest = await runtime(tmp_path / "b")
        other.capture_root = manager.capture_root
        root = manager.capture_root
        ended = Path(
            subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    "import sys; from pathlib import Path;"
                    "from nebula.v3.capture_ownership import create_capture_directory;"
                    "print(create_capture_directory(Path(sys.argv[1]), sys.argv[2]))",
                    str(root),
                    str(uuid4()),
                ],
                text=True,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            ).strip()
        )
        assert ended.is_dir()
        # Made by an older release that recorded no owner; one was last seen
        # before the host restarted.
        unowned = root / f"{uuid4()}-ab3_x9zq"
        previous_boot = root / f"{uuid4()}-cd4_y8wr"
        unrelated = root / "resolver-or-other"
        for directory in (unowned, previous_boot, unrelated):
            directory.mkdir()
        (previous_boot / ".seen-boot").write_text("an-earlier-boot")
        monkeypatch.setenv("NEBULA_TEMP_UNMANAGED_COMMAND_PROJECT_IDS", engagement.id)
        await manager.update_project_policy(
            engagement.id,
            execution_mode="host",
            host_access_acknowledged=True,
            approval_policy=AutomationApprovalPolicy.NEVER,
            network_enabled=False,
            runner_profile_id=None,
            max_timeout_ms=60_000,
        )
        gate = tmp_path / "gate"
        running = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="shared-root",
            request=RunCommandRequest(
                command=f"echo first; until [ -e {gate} ]; do sleep 0.05; done; echo second",
                cwd=".",
                background=True,
            ),
        )

        await other.startup()

        gate.touch()
        await asyncio.wait_for(
            asyncio.shield(manager._processes[running.process_id].final_task), 10
        )
        execution = (
            await store.list_entities(CommandExecution, engagement_id=engagement.id)
        )[0]
        assert execution.status == CommandExecutionStatus.COMPLETED
        assert execution.stdout_artifact_id
        assert not ended.exists()
        assert not previous_boot.exists()
        assert unowned.is_dir()
        assert unrelated.is_dir()
        await manager.shutdown()

    (await scenario())


async def test_host_command_returns_when_a_detached_grandchild_keeps_the_pipes(
    tmp_path,
):
    import os
    import signal
    import time

    daemon_pid: int | None = None

    async def scenario():
        nonlocal daemon_pid
        manager, _store, _, engagement, _ = await runtime(tmp_path)
        (
            await manager.update_project_policy(
                engagement.id,
                execution_mode="host",
                host_access_acknowledged=True,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=False,
                runner_profile_id=None,
                max_timeout_ms=20_000,
            )
        )
        started = time.monotonic()
        # The detached daemon inherits stdout/stderr and outlives bash.
        result = await asyncio.wait_for(
            manager.run_command(
                engagement_id=engagement.id,
                owner_kind="api",
                owner_id="detached-daemon",
                request=RunCommandRequest(
                    command="setsid sleep 30 </dev/null & echo launched $!"
                ),
            ),
            timeout=10,
        )
        elapsed = time.monotonic() - started
        assert result.status == CommandExecutionStatus.COMPLETED
        assert result.stdout.startswith("launched ")
        daemon_pid = int(result.stdout.split()[1])
        assert elapsed < 8, elapsed
        await asyncio.wait_for(manager.close_session(result.session_id), timeout=5)

    try:
        (await scenario())
    finally:
        if daemon_pid is not None:
            try:
                os.kill(daemon_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


async def test_automation_broker_refuses_replay_of_an_unknown_ledger_row(tmp_path):
    """MIS-2: a call whose ledger row is running/failed/cancelled without a
    trustworthy receipt is an unknown effect and is never executed again."""

    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )
        (
            await store.create(
                AgentRun(
                    id="run-ambiguous",
                    engagement_id=engagement.id,
                    objective="x",
                    status=RunStatus.RUNNING,
                    budget=RunBudget(
                        max_concurrency=1, max_delegation_depth=1, max_tool_calls=10
                    ),
                )
            )
        )
        scope = await store.get(ScopePolicy, engagement.scope_policy_id)
        for prior in (
            ToolCallStatus.RUNNING,
            ToolCallStatus.FAILED,
            ToolCallStatus.CANCELLED,
        ):
            invocation = ToolInvocation(
                engagement_id=engagement.id,
                run_id="run-ambiguous",
                origin=ToolCallOrigin.MISSION,
                tool_name="run_command",
                arguments={"command": f"echo {prior.value}", "cwd": "."},
                workspace=manager.workspace_resolver(engagement.id),
                idempotency_key=f"task:t1:turn:1:call:{prior.value}",
                requested_by="network_service",
            )
            call = await broker.ledger.reserve(invocation, broker.specs["run_command"])
            running = await broker.ledger.transition(call, ToolCallStatus.RUNNING)
            if prior != ToolCallStatus.RUNNING:
                await broker.ledger.transition(running, prior)
            before = len((await store.list_entities(CommandExecution)))
            with pytest.raises(AmbiguousToolState):
                await broker.execute(invocation, scope)
            after = len((await store.list_entities(CommandExecution)))
            assert after == before

    (await scenario())


async def test_automation_broker_resumes_a_waiting_approval_call_exactly_once(tmp_path):
    """MIS-2/MIS-3: an approved command parked at WAITING_APPROVAL runs once on
    resume, and a second resume of that consumed slot is refused."""

    async def scenario():
        manager, store, artifacts, engagement, _sessions = await runtime(tmp_path)
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.ALWAYS,
                network_enabled=False,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        broker = AutomationBroker(
            manager=manager,
            store=store,
            output_service=ToolOutputService(store, artifacts),
        )
        (
            await store.create(
                AgentRun(
                    id="run-approve",
                    engagement_id=engagement.id,
                    objective="scan",
                    status=RunStatus.RUNNING,
                    budget=RunBudget(
                        max_concurrency=1, max_delegation_depth=1, max_tool_calls=10
                    ),
                )
            )
        )
        scope = await store.get(ScopePolicy, engagement.scope_policy_id)
        invocation = ToolInvocation(
            engagement_id=engagement.id,
            run_id="run-approve",
            origin=ToolCallOrigin.MISSION,
            task_id="task-approve",
            tool_name="run_command",
            arguments={"command": "echo scan", "cwd": "."},
            workspace=manager.workspace_resolver(engagement.id),
            idempotency_key="task:task-approve:turn:1:call:0",
            requested_by="network_service",
        )
        with pytest.raises(ApprovalRequired) as paused:
            await broker.execute(invocation, scope)
        approval = paused.value.approval
        # The card is bound to this ledger slot and its Mission task.
        assert approval.tool_call_id is not None
        assert approval.task_id == "task-approve"
        parked = await store.get(ToolCall, approval.tool_call_id)
        assert parked.status == ToolCallStatus.WAITING_APPROVAL

        approved = await store.update(
            Approval,
            approval.id,
            {
                "status": ApprovalStatus.APPROVED,
                "decided_by": "operator",
                "decided_at": utc_now(),
            },
            expected_revision=approval.revision,
        )
        result = await broker.execute(invocation, scope, approval=approved)
        assert result.receipt is not None
        assert len((await store.list_entities(CommandExecution))) == 1

        # The consumed slot is now COMPLETE; resuming it again returns the same
        # durable receipt instead of running the command a second time.
        replay = await broker.execute(invocation, scope, approval=approved)
        assert replay.output == result.output
        assert len((await store.list_entities(CommandExecution))) == 1

    (await scenario())


async def test_cancelling_a_foreground_command_terminates_it_and_records_cancelled(
    tmp_path,
):
    """MIS-4: cancelling the task awaiting a foreground command stops the
    process and finalizes the execution as cancelled, never leaving it
    running with the execution stuck in running."""

    async def scenario():
        manager, store, _artifacts, engagement, sessions = await runtime(tmp_path)
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=60_000,
                expected_revision=policy.revision,
            )
        )
        (
            await store.create(
                AgentRun(
                    id="run-cancel",
                    engagement_id=engagement.id,
                    objective="cancel",
                    status=RunStatus.RUNNING,
                    budget=RunBudget(
                        max_concurrency=1, max_delegation_depth=1, max_tool_calls=10
                    ),
                )
            )
        )
        worker = asyncio.create_task(
            manager.run_command(
                engagement_id=engagement.id,
                owner_kind="mission",
                owner_id="run-cancel",
                request=RunCommandRequest(command="wait-forever"),
            )
        )
        for _ in range(200):
            await asyncio.sleep(0.01)
            if sessions and sessions[0].processes:
                break
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        # The process is stopped at once; the (shielded) finalizer then
        # records the outcome.
        assert sessions[0].processes[0]._done.done()
        [execution] = await store.list_entities(CommandExecution)
        for _ in range(200):
            execution = await store.get(CommandExecution, execution.id)
            if execution.status != CommandExecutionStatus.RUNNING:
                break
            await asyncio.sleep(0.01)
        assert execution.status == CommandExecutionStatus.CANCELLED

    (await scenario())


pytestmark = pytest.mark.anyio


def test_an_empty_command_folder_means_the_workspace():
    assert RunCommandRequest(command="id", cwd="").cwd == "."


@pytest.mark.parametrize("maximum", [16_384, 64])
@pytest.mark.parametrize(
    "secret",
    [
        "Hunter2 Correct-Horse",
        "ghp_" + "A1b2C3d4" * 5,
        "Bearer " + "A1b2C3d4" * 5,
        "-----BEGIN PRIVATE KEY-----\n" + "QUJD" * 16 + "\n-----END PRIVATE KEY-----",
    ],
)
async def test_output_parts_never_split_a_secret(tmp_path, secret, maximum):
    saved = {"db": secret} if secret.startswith("Hunter2") else {}
    path = tmp_path / "stdout"
    for cut in range(1, len(secret), 7):
        text = "x " * ((maximum - cut) // 2) + secret + " end " + "y" * 9_000
        path.write_bytes(text.encode())
        shown, offset = "", 0
        while offset < len(text):
            data, following = automation_runtime._read_increment(
                path, offset, maximum, secrets=saved, ended=True
            )
            assert following > offset
            offset = following
            shown += redact_text(scrub_bytes(data, saved).decode())
        assert secret[:12] not in shown and secret[-12:] not in shown
        assert shown.endswith(" end " + "y" * 9_000)


async def test_live_output_waits_only_for_a_saved_secret(tmp_path):
    path = tmp_path / "stdout"
    path.write_bytes(b"token mysql> ")
    read = automation_runtime._read_increment
    saved = {"db": "Hunter2-Horse"}
    assert read(path, 0, 100, secrets=saved, ended=False)[0] == b"token mysql> "
    path.write_bytes(b"value Hunter2")
    data, offset = read(path, 0, 100, secrets=saved, ended=False)
    assert (data, offset) == (b"value ", 6)
    # Once the command has ended nothing more can complete it.
    assert read(path, offset, 100, secrets=saved, ended=True)[0] == b"Hunter2"


async def test_a_session_that_lost_its_network_is_replaced_for_network_commands(
    tmp_path,
):
    manager, _store, _artifacts, engagement, sessions = await runtime(tmp_path)
    owner = {"engagement_id": engagement.id, "owner_kind": "api", "owner_id": "o"}
    first = await manager._get_or_create_session(**owner, needs_network=True)
    helper = SimpleNamespace(returncode=None)
    lost = ContainerRuntimeSession(
        runner=None, container_name="x", lease=SimpleNamespace(process=helper)
    )
    assert lost.network_lost is False
    helper.returncode = 1
    assert lost.network_lost is True

    first.backend.network_lost = True
    # A local command keeps the container and what runs in it.
    assert await manager._get_or_create_session(**owner) is first
    # Work still running there is named, never ended without a word.
    done = asyncio.get_running_loop().create_future()
    first.processes["p"] = SimpleNamespace(
        execution=SimpleNamespace(command="john hashes", process_id="p"),
        final_task=done,
    )
    with pytest.raises(AutomationRuntimeUnavailable, match="john hashes.*process p"):
        await manager._get_or_create_session(**owner, needs_network=True)
    assert manager._sessions[first.entity.id] is first
    first.processes.clear()
    second = await manager._get_or_create_session(**owner, needs_network=True)
    assert second is not first
    assert first.entity.status == "closed"
    await manager.shutdown()
