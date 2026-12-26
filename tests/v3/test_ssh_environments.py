from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3 import environments, ssh_environments
from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import (
    Approval,
    ApprovalStatus,
    AutomationProjectPolicy,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    SshEnvironment,
    SshEnvironmentApproval,
    SshEnvironmentProbe,
    ToolCallOrigin,
    utc_now,
)
from nebula.v3.environments import (
    SshEnvironmentService,
    SshEnvironmentSettings,
    build_ssh_tool_plugins,
    resolve_ssh_environments,
    ssh_tool_name,
)
from nebula.v3.runtime_platform import RuntimePlatform
from nebula.v3.storage import NebulaStore, NotFoundError
from nebula.v3.tools import ApprovalRequired, ToolInvocation
from tests.v3.test_ssh_memory_runner import FakeSshRunner
from nebula.v3.ssh_environments import (
    classify_ssh_failure,
    discover_hosts,
    parse_probe_output,
    parse_resolved_config,
    probe_host,
    remote_command_argv,
    remote_script,
)


def write_config(tmp_path, text, name="config"):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_discover_lists_concrete_hosts_with_aliases_and_comments(tmp_path):
    config = write_config(
        tmp_path,
        """
Host *
    ServerAliveInterval 30

Host labmac labmac-lan labmacs-Laptop.example
    # Resolve the laptop by its LAN hostname;
    # verify the model before every run.
    HostName labmacs-Laptop.example
    User labmac

# >>> managed block >>>
Host gpulab
    HostName 192.0.2.18
    # trailing comment is not a description
Host=bastion-*
    User ops
Match host foo exec "true"
    User nobody
""",
    )

    scan = discover_hosts(config)

    assert scan.exists
    assert [host.alias for host in scan.hosts] == ["labmac", "gpulab"]
    labmac, gpulab = scan.hosts
    assert labmac.aliases == (
        "labmac",
        "labmac-lan",
        "labmacs-Laptop.example",
    )
    assert (
        labmac.comment
        == "Resolve the laptop by its LAN hostname; verify the model before every run."
    )
    assert labmac.line == 5
    assert gpulab.comment == ""
    assert scan.skipped_patterns == ["*", "bastion-*"]
    assert scan.skipped_match_blocks == 1


def test_discover_follows_includes_once_and_keeps_first_alias_definition(tmp_path):
    (tmp_path / "config.d").mkdir()
    write_config(
        tmp_path / "config.d", "Host lab\n  User a\nHost dup\n  User b\n", "lab.conf"
    )
    config = write_config(
        tmp_path,
        "Host dup\n  User first\nInclude config.d/*.conf\nInclude config.d/*.conf\nInclude config\n",
    )

    scan = discover_hosts(config)

    assert [host.alias for host in scan.hosts] == ["dup", "lab"]
    assert scan.files_read == [str(config), str(tmp_path / "config.d" / "lab.conf")]


def test_discover_reports_missing_file(tmp_path):
    scan = discover_hosts(tmp_path / "absent")

    assert not scan.exists
    assert scan.hosts == []


def test_parse_resolved_config_keeps_only_operator_facts(monkeypatch, tmp_path):
    monkeypatch.setattr(
        ssh_environments.Path, "home", classmethod(lambda cls: tmp_path)
    )
    output = f"""user research
hostname 192.0.2.21
port 2222
identityfile {tmp_path}/.ssh/id_ed25519
identityfile /etc/ssh/shared_key
controlmaster auto
batchmode no
serveraliveinterval 0
stricthostkeychecking ask
sendenv LANG
"""

    resolved = parse_resolved_config("research", output)

    assert resolved.hostname == "192.0.2.21"
    assert resolved.user == "research"
    assert resolved.port == 2222
    assert resolved.identity_files == ("~/.ssh/id_ed25519", "/etc/ssh/shared_key")
    assert resolved.options == {"controlmaster": "auto", "stricthostkeychecking": "ask"}


def test_parse_resolved_config_hides_ssh_default_key_candidates(monkeypatch, tmp_path):
    monkeypatch.setattr(
        ssh_environments.Path, "home", classmethod(lambda cls: tmp_path)
    )
    defaults = "".join(
        f"identityfile {tmp_path}/.ssh/{name}\n"
        for name in ("id_rsa", "id_ecdsa", "id_ed25519")
    )

    assert (
        parse_resolved_config("lab", f"hostname lab\n{defaults}").identity_files == ()
    )
    assert parse_resolved_config(
        "lab", f"identityfile {tmp_path}/.ssh/id_ed25519\n"
    ).identity_files == ("~/.ssh/id_ed25519",)


def test_remote_command_runs_in_posix_shell_without_prompts(monkeypatch):
    monkeypatch.setattr(ssh_environments, "ssh_binary", lambda: "/usr/bin/ssh")

    argv = remote_command_argv("labmac", "ls -la 'a b'", cwd="~/research dir")

    assert argv[:8] == [
        "/usr/bin/ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-T",
        "--",
        "labmac",
    ]
    remote = shlex.split(argv[8])
    assert remote[:3] == ["exec", "/bin/sh", "-c"]
    assert remote[3].startswith("cd \"$HOME\"'/research dir' || ")
    assert remote[3].endswith("\nls -la 'a b'")


@pytest.mark.parametrize("shell", ["sh", "bash", "dash", "zsh", "busybox"])
@pytest.mark.parametrize(
    "command",
    [
        "make clean; rm -rf build",
        "test -d x || rm -rf build",
        "true\nrm -rf build",
        "rm -rf build &",
        "cat <<'EOF' | sh\nrm -rf build\nEOF",
        "rm -rf build",
    ],
)
def test_nothing_runs_when_the_remote_folder_is_missing(tmp_path, shell, command):
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is not installed")
    (tmp_path / "build").mkdir()
    argv = [shell, "sh"] if shell == "busybox" else [shell]
    for cwd in ("/nebula-missing/it's $HOME \\n", "~/gone", "gone", "-", "-P", "~x"):
        done = subprocess.run(
            [*argv, "-c", remote_script(command, cwd)],
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "OLDPWD": str(tmp_path),
                "CDPATH": "/",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert done.returncode == 1
        assert (
            done.stderr.splitlines()[-1]
            == f"The command was not run: cannot enter {cwd}"
        )
    assert (tmp_path / "build").is_dir()


@pytest.mark.parametrize(
    "cwd", ["~/a b", "a b", "-dash", "~odd", "it's $x", "  ", None]
)
def test_every_part_of_a_command_runs_in_the_remote_folder(tmp_path, cwd):
    name = (cwd or "").strip().removeprefix("~/")
    (tmp_path / name).mkdir(exist_ok=True)
    done = subprocess.run(
        ["/bin/sh", "-c", remote_script("false || pwd; cat <<EOF\nin $PWD\nEOF", cwd)],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    folder = str(tmp_path / name).rstrip("/")
    lines = [str(Path(line.removeprefix("in "))) for line in done.stdout.splitlines()]
    assert (lines, done.stderr) == ([folder, folder], "")


@pytest.mark.parametrize("alias", ["", "-oProxyCommand=x", "two words", "bastion-*"])
def test_remote_command_rejects_unsafe_aliases(monkeypatch, alias):
    monkeypatch.setattr(ssh_environments, "ssh_binary", lambda: "/usr/bin/ssh")

    with pytest.raises(ValueError):
        remote_command_argv(alias, "true")


@pytest.mark.parametrize(
    ("stderr", "status"),
    [
        ("Host key verification failed.", "host_key_untrusted"),
        ("research@1.2.3.4: Permission denied (publickey).", "auth_failed"),
        ("ssh: connect to host 1.2.3.4 port 22: Connection timed out", "unreachable"),
        (
            "ssh: Could not resolve hostname nope: Name or service not known",
            "unreachable",
        ),
        ("something else", "error"),
    ],
)
def test_classify_ssh_failure(stderr, status):
    assert classify_ssh_failure(stderr) == status


def test_parse_probe_output():
    result = parse_probe_output(
        "labmac",
        "system=Darwin\narch=arm64\nos=macOS 26.0\nmodel=Mac17,5\ntools= python3 git xcrun\nsudo=no\nnoise\n",
        38,
    )

    assert result.status == "reachable"
    assert (result.system, result.arch, result.os_version, result.model) == (
        "Darwin",
        "arm64",
        "macOS 26.0",
        "Mac17,5",
    )
    assert result.tools == ("python3", "git", "xcrun")
    assert result.passwordless_sudo is False
    assert result.latency_ms == 38


def test_probe_classifies_connection_failures(monkeypatch):
    monkeypatch.setattr(ssh_environments, "ssh_binary", lambda: "/usr/bin/ssh")

    def fake_run(argv, **kwargs):
        assert kwargs["stdin"] is subprocess.DEVNULL
        return subprocess.CompletedProcess(
            argv, 255, "", "Host key verification failed.\n"
        )

    monkeypatch.setattr(ssh_environments.subprocess, "run", fake_run)

    result = probe_host("pi-one")

    assert result.status == "host_key_untrusted"
    assert result.detail == "Host key verification failed."


CONFIG = """
Host labmac labmac-lan
    # Apple Silicon lab Mac
    HostName labmacs-Laptop.example
    User labmac
Host gpulab
    HostName 192.0.2.18
"""


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(ssh_environments, "ssh_binary", lambda: None)
    store = NebulaStore(tmp_path / "nebula.db")
    probes = []

    def fake_probe(alias):
        probes.append(alias)
        return ssh_environments.SshProbeResult(
            alias=alias,
            status="reachable",
            latency_ms=38,
            system="Darwin",
            os_version="macOS 26.0",
            arch="arm64",
            model="Mac17,5",
            tools=("python3", "git"),
            passwordless_sudo=False,
        )

    config = write_config(tmp_path, CONFIG)
    result = SshEnvironmentService(store, config_path=config, probe=fake_probe)
    result.probes = probes
    return result


async def test_discovery_joins_config_hosts_with_saved_settings(service):
    (
        await service.save(
            "gpulab", SshEnvironmentSettings(enabled=True, display_name="Gpulab")
        )
    )
    orphan = SshEnvironment(id="ssh:retired", alias="retired", enabled=True)
    (await service.store.create(orphan))

    discovery = await service.discover()

    assert discovery.config_exists
    assert [(host.alias, host.in_config) for host in discovery.hosts] == [
        ("labmac", True),
        ("gpulab", True),
        ("retired", False),
    ]
    labmac, gpulab, _ = discovery.hosts
    assert labmac.environment is None
    assert labmac.comment == "Apple Silicon lab Mac"
    assert gpulab.environment.enabled and gpulab.environment.label == "Gpulab"


async def test_save_creates_once_then_updates_and_rejects_unknown_hosts(service):
    created = await service.save(
        "labmac",
        SshEnvironmentSettings(enabled=True, working_directory=" ~/research "),
    )
    updated = await service.save(
        "labmac",
        SshEnvironmentSettings(
            notes="Verify the model first.", expected_revision=created.revision
        ),
    )

    assert created.id == "ssh:labmac"
    assert created.command_approval == SshEnvironmentApproval.ASK
    assert updated.enabled and updated.working_directory == "~/research"
    assert updated.notes == "Verify the model first."
    assert len((await service.saved())) == 1
    with pytest.raises(NotFoundError):
        (await service.save("not-in-config", SshEnvironmentSettings(enabled=True)))


async def test_probe_records_fingerprint_and_forget_removes_settings(service):
    probed = await service.probe("labmac")

    assert service.probes == ["labmac"]
    assert not probed.enabled
    assert probed.last_probe.status == "reachable"
    assert probed.last_probe.model == "Mac17,5"
    (await service.forget("labmac"))
    assert (await service.get("labmac")) is None


async def test_chat_selection_defaults_to_enabled_hosts_and_rejects_disabled(service):
    (await service.save("labmac", SshEnvironmentSettings(enabled=True)))
    (await service.save("gpulab", SshEnvironmentSettings(enabled=False)))

    assert [
        item.alias for item in (await resolve_ssh_environments(service.store, None))
    ] == ["labmac"]
    assert (await resolve_ssh_environments(service.store, [])) == ()
    with pytest.raises(ValueError, match="not enabled"):
        (await resolve_ssh_environments(service.store, ["ssh:gpulab"]))


async def test_chat_selection_adds_optional_config_metadata_to_model_tool(service):
    (
        await service.save(
            "labmac",
            SshEnvironmentSettings(enabled=True, notes="Prefer it for release tests."),
        )
    )

    selected = await resolve_ssh_environments(
        service.store, ["ssh:labmac"], config_path=service.config_path
    )
    plugin = build_ssh_tool_plugins(selected)[0]

    assert selected[0].notes == (
        "SSH config metadata: Apple Silicon lab Mac\n"
        "Nebula notes: Prefer it for release tests."
    )
    assert "SSH config metadata: Apple Silicon lab Mac" in plugin.spec.description
    assert "Nebula notes: Prefer it for release tests." in plugin.spec.description
    # Enrichment is per turn; discovery never overwrites the operator's saved notes.
    assert (await service.get("labmac")).notes == "Prefer it for release tests."


async def test_chat_selection_without_config_metadata_keeps_saved_notes(service):
    (
        await service.save(
            "gpulab", SshEnvironmentSettings(enabled=True, notes="Use for CUDA work.")
        )
    )

    selected = await resolve_ssh_environments(
        service.store, ["ssh:gpulab"], config_path=service.config_path
    )

    assert selected[0].notes == "Use for CUDA work."
    assert (
        "SSH config metadata:"
        not in build_ssh_tool_plugins(selected)[0].spec.description
    )


async def test_several_hosts_can_be_enabled_for_one_chat_at_once(service):
    (await service.save("labmac", SshEnvironmentSettings(enabled=True)))
    (await service.save("gpulab", SshEnvironmentSettings(enabled=True)))

    discovery = await service.discover()
    assert [host.environment.enabled for host in discovery.hosts] == [True, True]
    automatic = await resolve_ssh_environments(service.store, None)
    assert [item.alias for item in automatic] == ["gpulab", "labmac"]
    explicit = await resolve_ssh_environments(
        service.store, ["ssh:labmac", "ssh:gpulab"]
    )
    assert [item.alias for item in explicit] == ["labmac", "gpulab"]
    assert [plugin.spec.name for plugin in build_ssh_tool_plugins(automatic)] == [
        "ssh.gpulab.run_command",
        "ssh.labmac.run_command",
    ]


async def test_api_lists_saves_probes_and_forgets(service):
    client = TestClient(
        create_app(
            service.store, allow_unauthenticated=True, ssh_environment_service=service
        )
    )

    listed = await client.get("/api/v1/ssh-environments")
    saved = await client.put(
        "/api/v1/ssh-environments/labmac",
        json={"enabled": True, "command_approval": "allow"},
    )
    probed = await client.post("/api/v1/ssh-environments/labmac/probe")
    missing = await client.put("/api/v1/ssh-environments/nope", json={"enabled": True})
    forgotten = await client.delete("/api/v1/ssh-environments/labmac")

    assert listed.status_code == 200
    assert [host["alias"] for host in listed.json()["hosts"]] == ["labmac", "gpulab"]
    assert saved.status_code == 200 and saved.json()["command_approval"] == "allow"
    assert probed.json()["last_probe"]["os_version"] == "macOS 26.0"
    assert probed.json()["enabled"] is True
    assert missing.status_code == 404
    assert forgotten.status_code == 204
    assert (await client.get("/api/v1/ssh-environments")).json()["hosts"][0][
        "environment"
    ] is None


def test_tool_spec_describes_host_and_follows_approval_policy():
    environment = SshEnvironment(
        id="ssh:labmacs-Laptop.example",
        alias="labmacs-Laptop.example",
        display_name="Lab Mac",
        enabled=True,
        notes="Verify the model first.",
        working_directory="~/research",
        last_probe=SshEnvironmentProbe(
            status="reachable",
            os_version="macOS 26.0",
            arch="arm64",
            model="Mac17,5",
            passwordless_sudo=False,
        ),
    )
    allowed = environment.model_copy(
        update={"command_approval": SshEnvironmentApproval.ALLOW}
    )

    ask_plugin, allow_plugin = build_ssh_tool_plugins((environment, allowed))

    assert ask_plugin.spec.name == ssh_tool_name("labmacs-Laptop.example")
    assert ask_plugin.spec.name.startswith("ssh.labmacs-laptop-example-")
    assert ssh_tool_name("gpulab") == "ssh.gpulab.run_command"
    assert ask_plugin.spec.requires_approval is True
    assert allow_plugin.spec.requires_approval is False
    description = ask_plugin.spec.description
    assert description.splitlines()[0] == (
        "Run a shell command on the operator's machine Lab Mac (SSH host labmacs-Laptop.example)."
    )
    for fragment in (
        "macOS 26.0 arm64",
        "Mac17,5",
        "do not use sudo",
        "~/research",
        "Verify the model first.",
    ):
        assert fragment in description


def _local_shell(monkeypatch):
    """Run the would-be remote script locally instead of over ssh."""

    def argv(alias, command, *, cwd=None, path=None, connect_timeout=10):
        return ["/bin/sh", "-c", remote_script(command, cwd)]

    monkeypatch.setattr(environments.ssh, "remote_command_argv", argv)


class _LocalMemoryRunner(FakeSshRunner):
    """A host with the protected memory runner; admitted scripts run locally."""

    async def run(self, job_id, command, *, timeout_seconds):
        await super().run(job_id, command, timeout_seconds=timeout_seconds)
        process = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout_seconds)
        return process.returncode, stdout, stderr, False


def _managed_host(monkeypatch, runner_type=_LocalMemoryRunner):
    """Give the host a protected memory runner; raw SSH must never be used."""

    async def raw(*_args, **_kwargs):
        raise AssertionError("raw SSH must not run")

    monkeypatch.setattr(environments, "run_remote_command", raw)
    monkeypatch.setattr(
        environments, "SshMemoryRunner", lambda alias, **_: runner_type(alias)
    )


async def _platform_components(tmp_path, store, environment):
    (await store.create(Engagement(id="eng-1", name="Lab")))
    (
        await store.create(
            ChatTurn(
                id="turn-1",
                engagement_id="eng-1",
                session_id="session-1",
                provider_profile_id="provider-1",
                model="m",
                status=ChatTurnStatus.ROUTING,
            )
        )
    )
    platform = RuntimePlatform(
        store=store,
        artifact_store=ArtifactStore(tmp_path / "artifacts"),
        data_root=tmp_path / "core",
    )
    return await platform.chat_components(
        engagement_id="eng-1",
        turn_id="turn-1",
        provider=None,
        model="m",
        ssh_environments=(environment,),
        allow_empty=True,
    )


def _invocation(components, tool_name, arguments):
    return ToolInvocation(
        engagement_id="eng-1",
        run_id="turn-1",
        origin=ToolCallOrigin.CHAT,
        chat_turn_id="turn-1",
        tool_name=tool_name,
        arguments=arguments,
        workspace=components.workspace,
        idempotency_key="chat:turn-1:step:0",
    )


async def test_allowed_host_runs_through_the_broker_and_records_output(
    tmp_path, monkeypatch
):
    _managed_host(monkeypatch)
    store = NebulaStore(tmp_path / "nebula.db")
    environment = SshEnvironment(
        id="ssh:lab",
        alias="lab",
        enabled=True,
        working_directory=str(tmp_path),
        command_approval=SshEnvironmentApproval.ALLOW,
    )
    components = await _platform_components(tmp_path, store, environment)
    name = ssh_tool_name("lab")

    assert name in components.specs
    result = await components.broker.execute(
        _invocation(components, name, {"command": "pwd; echo oops >&2; exit 3"}),
        components.scope,
    )

    assert result.exit_code == 3
    assert result.execution["memory_managed"] is True
    assert result.execution["ssh_alias"] == "lab"
    assert result.execution["cwd"] == str(tmp_path)
    assert result.receipt is not None


async def test_ssh_start_failure_records_diagnostic_and_returns_failed_receipt(
    tmp_path,
    monkeypatch,
):
    class UnavailableRunner(FakeSshRunner):
        async def run(self, job_id, command, *, timeout_seconds):
            raise OSError("private remote path /secret/work was unavailable")

    _managed_host(monkeypatch, UnavailableRunner)
    store = NebulaStore(tmp_path / "nebula.db")
    environment = SshEnvironment(
        id="ssh:lab",
        alias="lab",
        enabled=True,
        command_approval=SshEnvironmentApproval.ALLOW,
    )
    components = await _platform_components(tmp_path, store, environment)
    recorded = []
    monkeypatch.setattr(
        environments,
        "record_caught_exception",
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )
    result = await components.broker.execute(
        _invocation(components, ssh_tool_name("lab"), {"command": "true"}),
        components.scope,
    )

    assert result.exit_code == 1
    assert recorded[0][0][:3] == (
        "runtime",
        "runtime.ssh.command_start_failed",
        "An SSH command could not start.",
    )
    assert isinstance(recorded[0][0][3], OSError)
    assert recorded[0][1] == {
        "stage": "execute",
        "metadata": {"transport": "ssh", "operation": "run_command"},
    }


async def test_ask_host_stops_for_approval_then_runs_once_approved(
    tmp_path, monkeypatch
):
    _managed_host(monkeypatch)
    store = NebulaStore(tmp_path / "nebula.db")
    environment = SshEnvironment(id="ssh:lab", alias="lab", enabled=True)
    components = await _platform_components(tmp_path, store, environment)
    invocation = _invocation(
        components, ssh_tool_name("lab"), {"command": "echo hello"}
    )

    with pytest.raises(ApprovalRequired) as pending:
        (await components.broker.execute(invocation, components.scope))
    approval = await store.update(
        Approval,
        pending.value.approval.id,
        {
            "status": ApprovalStatus.APPROVED,
            "decided_by": "operator",
            "decided_at": utc_now(),
        },
    )
    result = await components.broker.execute(
        invocation, components.scope, approval=approval
    )

    assert result.exit_code == 0


async def test_project_never_policy_auto_approves_provider_ssh_tool(
    tmp_path, monkeypatch
):
    _managed_host(monkeypatch)
    store = NebulaStore(tmp_path / "nebula.db")
    (
        await store.create(
            AutomationProjectPolicy(
                id="automation:eng-1",
                engagement_id="eng-1",
                approval_policy="never",
            )
        )
    )
    environment = SshEnvironment(id="ssh:lab", alias="lab", enabled=True)
    components = await _platform_components(tmp_path, store, environment)

    result = await components.broker.execute(
        _invocation(components, ssh_tool_name("lab"), {"command": "echo approved"}),
        components.scope,
    )

    assert result.exit_code == 0
    assert (await store.list_entities(Approval, engagement_id="eng-1")) == []


async def test_remote_command_timeout_stops_the_process(monkeypatch):
    _local_shell(monkeypatch)

    exit_code, _, _, timed_out = await environments.run_remote_command(
        "lab", "sleep 5", cwd=None, timeout_seconds=1
    )

    assert timed_out and exit_code is None


def _process_alive(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            state = handle.read().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state != "Z"


async def test_cancelled_remote_command_stops_the_process(monkeypatch, tmp_path):
    import os
    import signal
    import time

    _local_shell(monkeypatch)
    marker = tmp_path / "pid"
    command = f"echo $$ > {shlex.quote(str(marker))}; exec sleep 30"

    async def scenario():
        task = asyncio.create_task(
            environments.run_remote_command(
                "lab", command, cwd=None, timeout_seconds=60
            )
        )
        while not marker.exists() or not marker.read_text().strip():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return int(marker.read_text())

    pid = await scenario()
    deadline = time.monotonic() + 2
    while _process_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    if _process_alive(pid):
        os.killpg(pid, signal.SIGKILL)
        pytest.fail("the remote command kept running after the turn was cancelled")


pytestmark = pytest.mark.anyio


class _HarnessChat:
    """A harness chat whose project offers the command tool."""

    def __init__(self, env):
        self.env = env
        self.id = None

    async def hosts(self, prompt="hello", ids=None):
        """Send one message and return the hosts its turn was given."""

        from tests.v3.test_harness_failover import CODEX_MODEL

        chat, owner, turn = await self.env.runtime.prepare_chat(
            engagement_id="project",
            profile_id="codex",
            model=CODEX_MODEL,
            prompt=prompt,
            chat_session_id=self.id,
            harness_session_id=None,
            mcp_server_ids=[],
            ssh_environment_ids=ids,
        )
        self.id = chat.id
        self.turn_id = turn.id
        await self.env.runtime.start_chat_turn(turn.id)
        await self.env.settled()
        return owner.request_snapshot["ssh_environment_ids"]

    async def host(self, alias):
        return (
            await self.env.store.create(SshEnvironment(alias=alias, enabled=True))
        ).id

    async def enable(self, host_id, enabled):
        await self.env.store.update(SshEnvironment, host_id, {"enabled": enabled})


@pytest.fixture
async def harness_chat(tmp_path, monkeypatch):
    from tests.v3.test_harness_failover import _env

    monkeypatch.setattr(
        ssh_environments, "discover_hosts", lambda _path=None: SimpleNamespace(hosts=[])
    )
    env = await _env(tmp_path)
    snapshot = type(env.runtime)._oci_snapshot

    def with_command_tool(components):
        value = snapshot(components)
        return {**value, "tool_names": [*value["tool_names"], "run_command"]}

    monkeypatch.setattr(env.runtime, "_oci_snapshot", with_command_tool)
    yield _HarnessChat(env)
    await env.close()


@pytest.mark.anyio
async def test_harness_chat_without_a_host_choice_follows_the_enabled_hosts(
    harness_chat,
):
    one = await harness_chat.host("one")
    assert await harness_chat.hosts() == [one]
    two = await harness_chat.host("two")
    assert await harness_chat.hosts() == [one, two]
    await harness_chat.enable(one, False)
    assert await harness_chat.hosts() == [two]
    await harness_chat.env.store.delete(SshEnvironment, two)
    assert await harness_chat.hosts() == []


@pytest.mark.anyio
async def test_harness_chat_host_choice_is_kept_and_never_widened(harness_chat):
    one, two = await harness_chat.host("one"), await harness_chat.host("two")
    assert await harness_chat.hosts(ids=[one]) == [one]
    assert await harness_chat.hosts() == [one]
    await harness_chat.enable(one, False)
    # The chosen host is gone for now: nothing takes its place.
    assert await harness_chat.hosts() == []
    with pytest.raises(ValueError, match="not enabled"):
        await harness_chat.hosts(ids=[one])
    await harness_chat.enable(one, True)
    assert await harness_chat.hosts() == [one]
    assert await harness_chat.hosts(ids=[]) == []
    assert await harness_chat.hosts() == []
    assert two


@pytest.mark.anyio
@pytest.mark.parametrize("chosen", [False, True])
async def test_harness_retry_keeps_the_host_choice(harness_chat, chosen):
    from nebula.v3.domain import ChatSession, HarnessKind, HarnessTurn
    from nebula.v3.harnesses import HarnessTurnFailedError

    one = await harness_chat.host("one")
    harness_chat.env.adapters[HarnessKind.CODEX_APP_SERVER].failures.append(
        HarnessTurnFailedError("failed", reason_code="dependency_unavailable")
    )
    await harness_chat.hosts(ids=[one] if chosen else None)
    await harness_chat.enable(one, False)
    two = await harness_chat.host("two")
    env = harness_chat.env
    retried = await env.runtime.retry_turn(harness_chat.turn_id)
    await env.settled()
    turn = await env.store.get(HarnessTurn, retried.id)
    owner = await env.store.get(ChatTurn, turn.chat_turn_id)
    assert owner.request_snapshot["ssh_environment_ids"] == ([] if chosen else [two])
    chat = await env.store.get(ChatSession, harness_chat.id)
    assert chat.metadata["core_tool_selection"]["ssh_environment_ids"] == (
        [one] if chosen else None
    )


async def test_discovery_resolves_hosts_off_the_event_loop(service, monkeypatch):
    monkeypatch.setattr(ssh_environments, "ssh_binary", lambda: "/usr/bin/ssh")
    loop = asyncio.get_running_loop()

    def resolve(alias, path):
        # Only works while the loop is free to serve other requests; on the
        # loop's own thread this wait could never finish.
        asyncio.run_coroutine_threadsafe(
            service.save(alias, SshEnvironmentSettings(enabled=True)), loop
        ).result(timeout=5)
        if alias == "gpulab":
            raise ValueError("synthetic resolve failure")
        return parse_resolved_config(alias, "hostname 192.0.2.1\nport 22\n")

    monkeypatch.setattr(ssh_environments, "resolve_host", resolve)

    labmac, gpulab = (await service.discover()).hosts
    assert labmac.resolved.hostname == "192.0.2.1" and labmac.resolve_error is None
    assert gpulab.resolved is None
    assert gpulab.resolve_error == "synthetic resolve failure"
    # A setting saved while the hosts resolved is in the answer.
    assert labmac.environment.enabled and gpulab.environment.enabled


def test_discover_ignores_a_comment_after_the_host_names(tmp_path):
    config = write_config(
        tmp_path,
        """
Host box # bob's lab machine
    HostName 192.0.2.10
Host lab build#2
    HostName 192.0.2.20
""",
    )
    hosts = discover_hosts(config).hosts
    assert [host.aliases for host in hosts] == [("box",), ("lab", "build#2")]


async def test_describing_ssh_hosts_leaves_core_free(tmp_path, monkeypatch):
    """``ssh -G`` may take seconds, for example with a slow ``Match exec``."""

    def resolve(alias, path=None):
        time.sleep(0.6)
        raise ValueError(alias)

    monkeypatch.setattr(ssh_environments, "resolve_host", resolve)
    monkeypatch.setattr(ssh_environments, "_core_host_cache", {})
    longest = 0.0

    async def beat():
        nonlocal longest
        while True:
            started = time.monotonic()
            await asyncio.sleep(0.01)
            longest = max(longest, time.monotonic() - started)

    store = NebulaStore(tmp_path / "v3.db")
    task = asyncio.create_task(beat())
    try:
        await _platform_components(
            tmp_path, store, SshEnvironment(alias="gpulab", enabled=True)
        )
    finally:
        task.cancel()
    assert ssh_environments._core_host_cache
    assert longest < 0.5
