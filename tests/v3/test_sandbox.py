from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import sys
import asyncio
import os
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from nebula.v3.sandbox import (
    AnalysisOnlyRunner,
    ContainerEgressController,
    ContainerImagePreparer,
    ContainerRuntimeType,
    ContainerSandboxRunner,
    EgressRule,
    RunnerIsolationMode,
    RunnerPlatform,
    RunnerProfile,
    SandboxContainerUser,
    SandboxError,
    SandboxExecutionKind,
    SandboxNetwork,
    SandboxPublishedPort,
    SandboxRequest,
    SandboxRootFilesystem,
    SandboxTerminalProcess,
    SandboxUnavailable,
    SandboxWorkspaceAccess,
    _ContainerEgressLease,
    _read_limited_stream,
)


DIGEST_IMAGE = "registry.invalid/nebula-tool@sha256:" + "a" * 64


def _security_tool_manifest():
    return (
        json.dumps(
            {
                "schema": "nebula.kali-security-tools/v1",
                "packages": ["hashcat", "nmap"],
                "tools": ["hashcat", "nmap"],
                "provenance": {"hashcat": ["hashcat"], "nmap": ["nmap"]},
                "runtime_binaries": [
                    {"name": "bash", "path": "/usr/bin/bash", "version": "5"},
                    {"name": "curl", "path": "/usr/bin/curl", "version": "8"},
                    {"name": "git", "path": "/usr/bin/git", "version": "2"},
                    {"name": "hashcat", "path": "/usr/bin/hashcat", "version": "6"},
                    {"name": "nmap", "path": "/usr/bin/nmap", "version": "7"},
                    {"name": "python3", "path": "/usr/bin/python3", "version": "3"},
                    {"name": "rg", "path": "/usr/bin/rg", "version": "14"},
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    )


@pytest.fixture
def notebook_build_resources(tmp_path, monkeypatch):
    runtime = tmp_path / "notebook-runtime"
    runtime.mkdir()
    worker = Path(__file__).resolve().parents[2] / "packaging/notebook/worker.py"
    (runtime / "worker.py").write_bytes(worker.read_bytes())
    # Runtime commands are mocked; image preparation only copies this fixture.
    uv = runtime / "uv"
    uv.write_bytes(b"#!/bin/sh\nexit 0\n")
    uv.chmod(0o755)
    monkeypatch.setenv("NEBULA_NOTEBOOK_RUNTIME_DIR", str(runtime))


def _request(tmp_path, **changes):
    values = {
        "image": DIGEST_IMAGE,
        "command": ["nmap", "-sV", "10.20.30.40"],
        "workspace": tmp_path,
    }
    values.update(changes)
    return SandboxRequest(**values)


async def test_analysis_only_runner_fails_closed_instead_of_using_host(tmp_path):
    runner = AnalysisOnlyRunner()
    available, reason = await runner.available()
    assert available is False
    assert "container runner" in reason
    with pytest.raises(SandboxUnavailable, match="never fall back to the host"):
        (await runner.run(_request(tmp_path)))


async def test_stream_reader_can_capture_without_retaining_a_second_memory_copy():
    async def scenario():
        reader = asyncio.StreamReader()
        payload = b"nmap-line\n" * 100_000
        reader.feed_data(payload)
        reader.feed_eof()
        captured = 0

        async def persist(_stream: str, chunk: bytes) -> None:
            nonlocal captured
            captured += len(chunk)

        retained, truncated, observed = await _read_limited_stream(
            reader,
            32,
            stream="stdout",
            on_chunk=persist,
            retain=False,
        )
        assert retained == b""
        assert truncated is False
        assert observed == len(payload)
        assert captured == len(payload)

    (await scenario())


async def test_nonblocking_pty_backpressure_waits_without_recording_an_error(
    monkeypatch,
):
    waits: list[bool] = []
    diagnostics: list[BaseException] = []
    reads = iter([BlockingIOError(), b"ready"])
    writes = iter([BlockingIOError(), 5])

    async def wait_for_fd(_descriptor: int, *, writable: bool) -> None:
        waits.append(writable)

    def read(_descriptor: int, _maximum: int) -> bytes:
        result = next(reads)
        if isinstance(result, BaseException):
            raise result
        return result

    def write(_descriptor: int, _data) -> int:
        result = next(writes)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr("nebula.v3.sandbox.os.set_blocking", lambda *_args: None)
    monkeypatch.setattr("nebula.v3.sandbox.os.read", read)
    monkeypatch.setattr("nebula.v3.sandbox.os.write", write)
    monkeypatch.setattr("nebula.v3.sandbox._wait_for_fd", wait_for_fd)
    monkeypatch.setattr(
        "nebula.v3.sandbox.record_caught_exception",
        lambda _feature, _event, _message, error, **_context: diagnostics.append(error),
    )
    terminal = SandboxTerminalProcess(
        process=object(),  # type: ignore[arg-type]
        master_fd=17,
        container_name="nebula-terminal-backpressure",
        runner=object(),  # type: ignore[arg-type]
    )

    assert (await terminal.read()) == b"ready"
    (await terminal.write(b"ready"))

    assert waits == [False, True]
    assert diagnostics == []


def test_sandbox_request_rejects_nul_and_unbounded_scoped_network(tmp_path):
    with pytest.raises(ValidationError, match="NUL"):
        _request(tmp_path, command=["sh", "bad\x00argument"])
    with pytest.raises(ValidationError, match="network_name"):
        _request(tmp_path, network=SandboxNetwork.SCOPED)


def test_container_argv_is_direct_and_contains_hardening_flags(tmp_path):
    runner = ContainerSandboxRunner(
        runtime="/usr/bin/podman",
        egress_enforced_networks={"nebula-scope-eng-1"},
    )
    request = _request(
        tmp_path,
        network=SandboxNetwork.SCOPED,
        network_name="nebula-scope-eng-1",
        pinned_hosts={"target.example.test": "10.20.30.40"},
        environment={
            "HOME": "/tmp",
            "LANG": "C.UTF-8",
            "PATH": "/usr/local/bin:/usr/bin:/bin",
        },
    )
    workspace = runner._validate(request)
    argv = runner._argv(request, workspace)

    assert argv[:3] == ["/usr/bin/podman", "run", "--rm"]
    assert "--name=nebula-tool" in argv
    assert "--pull=never" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert "--user=65532:65532" in argv
    assert "--network=nebula-scope-eng-1" in argv
    assert "--add-host=target.example.test:10.20.30.40" in argv
    assert "HOME=/tmp" in argv
    assert "PATH=/usr/local/bin:/usr/bin:/bin" in argv
    assert argv[-4:] == [DIGEST_IMAGE, "nmap", "-sV", "10.20.30.40"]
    assert all(value not in {"sh", "-c", "/bin/sh"} for value in argv[:-4])


def test_container_namespace_argv_leaves_host_pins_on_egress_owner(tmp_path):
    runner = ContainerSandboxRunner(runtime="/usr/bin/docker")
    request = _request(
        tmp_path,
        network=SandboxNetwork.SCOPED,
        execution_kind=SandboxExecutionKind.NETWORK_TOOL,
        egress_rules=[EgressRule(address="10.20.30.40", ports=[443])],
        pinned_hosts={"target.example.test": "10.20.30.40"},
    )

    argv = runner._argv(
        request,
        runner._validate(request),
        network_mode="container:nebula-call-egress",
    )

    assert "--network=container:nebula-call-egress" in argv
    assert not any(value.startswith("--add-host=") for value in argv)


def test_container_none_argv_can_join_a_loopback_only_helper_namespace(tmp_path):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    request = _request(tmp_path, network=SandboxNetwork.NONE)

    argv = runner._argv(
        request,
        tmp_path,
        network_mode="container:nebula-debug-egress",
    )

    assert "--network=container:nebula-debug-egress" in argv
    assert "--network=none" not in argv
    assert not any(value.startswith("--add-host=") for value in argv)

    with pytest.raises(SandboxError, match="explicit container namespace"):
        runner._argv(request, tmp_path, network_mode="bridge")


def test_container_terminal_argv_adds_tty_without_host_shell_fallback(tmp_path):
    runner = ContainerSandboxRunner(runtime="/usr/bin/docker")
    request = _request(
        tmp_path,
        command=["/bin/bash", "--noprofile", "--norc", "-i"],
        workspace_access=SandboxWorkspaceAccess.WRITE,
    )
    workspace = runner._validate(request)
    argv = runner._argv(
        request,
        workspace,
        container_name="nebula-terminal-abc123",
        interactive=True,
        tty=True,
    )

    assert argv[:3] == ["/usr/bin/docker", "run", "--rm"]
    assert "--interactive" in argv
    assert "--tty" in argv
    assert "--network=none" in argv
    assert f"--mount=type=bind,src={tmp_path.resolve()},dst=/workspace" in argv
    assert argv[-5:] == [
        DIGEST_IMAGE,
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-i",
    ]
    assert all(value not in {"-c", "/bin/sh"} for value in argv[:-5])
    with pytest.raises(SandboxError, match="requires interactive"):
        runner._argv(request, workspace, tty=True)


def test_human_terminal_alone_can_be_root_writable_and_unrestricted(tmp_path):
    runner = ContainerSandboxRunner(runtime="/usr/bin/docker")
    request = _request(
        tmp_path,
        image="sha256:" + "a" * 64,
        command=["/bin/bash", "--noprofile", "--norc", "-i"],
        workspace_access=SandboxWorkspaceAccess.WRITE,
        network=SandboxNetwork.UNRESTRICTED,
        execution_kind=SandboxExecutionKind.HUMAN_TERMINAL,
        container_user=SandboxContainerUser.ROOT,
        root_filesystem=SandboxRootFilesystem.WRITABLE,
        published_ports=[
            {"port": 3000, "protocol": "tcp"},
            {"port": 5353, "protocol": "udp"},
        ],
    )
    argv = runner._argv(request, runner._validate(request), interactive=True, tty=True)

    assert "--network=bridge" in argv
    assert "--user=0:0" in argv
    assert "--read-only" not in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert "--publish=127.0.0.1:3000:3000/tcp" in argv
    assert "--publish=127.0.0.1:5353:5353/udp" in argv
    assert "--privileged" not in argv

    with pytest.raises(ValidationError, match="reserved for human terminals"):
        _request(
            tmp_path,
            published_ports=[{"port": 8080, "protocol": "tcp"}],
        )

    with pytest.raises(SandboxError, match="pinned by sha256 digest"):
        runner._validate(_request(tmp_path, image="sha256:" + "a" * 64))

    for changes in (
        {"network": SandboxNetwork.UNRESTRICTED},
        {"container_user": SandboxContainerUser.ROOT},
        {"root_filesystem": SandboxRootFilesystem.WRITABLE},
    ):
        with pytest.raises(ValidationError):
            _request(
                tmp_path, execution_kind=SandboxExecutionKind.LOCAL_TOOL, **changes
            )


def test_workspace_owner_is_limited_to_offline_read_only_workspace_tools(tmp_path):
    request = _request(
        tmp_path,
        workspace_access=SandboxWorkspaceAccess.READ,
        container_user=SandboxContainerUser.WORKSPACE_OWNER,
    )

    assert request.container_user is SandboxContainerUser.WORKSPACE_OWNER

    with pytest.raises(ValidationError, match="offline read-only workspace tools"):
        _request(
            tmp_path,
            workspace_access=SandboxWorkspaceAccess.WRITE,
            container_user=SandboxContainerUser.WORKSPACE_OWNER,
        )


def test_workspace_owner_resolves_to_isolated_namespace_owner(tmp_path):
    runner = ContainerSandboxRunner(runtime="/usr/bin/docker")
    request = _request(
        tmp_path,
        workspace_access=SandboxWorkspaceAccess.READ,
        container_user=SandboxContainerUser.WORKSPACE_OWNER,
    )

    argv = runner._argv(request, runner._validate(request))

    assert "--user=0:0" in argv
    assert "--cap-drop=ALL" in argv
    assert "--read-only" in argv
    assert "--network=none" in argv


def test_shell_history_environment_is_reserved_for_human_terminals(tmp_path):
    runner = ContainerSandboxRunner(runtime="/usr/bin/docker")
    with pytest.raises(SandboxError, match="reserved for human terminals"):
        runner._validate(
            _request(tmp_path, environment={"PROMPT_COMMAND": "printf marker"})
        )

    request = _request(
        tmp_path,
        image="sha256:" + "a" * 64,
        command=["/bin/bash", "--noprofile", "--norc", "-i"],
        workspace_access=SandboxWorkspaceAccess.WRITE,
        network=SandboxNetwork.UNRESTRICTED,
        execution_kind=SandboxExecutionKind.HUMAN_TERMINAL,
        container_user=SandboxContainerUser.ROOT,
        root_filesystem=SandboxRootFilesystem.WRITABLE,
        environment={
            "HISTFILE": "/dev/null",
            "PROMPT_COMMAND": "printf marker",
        },
    )
    argv = runner._argv(
        request,
        runner._validate(request),
        container_name="nebula-terminal-history",
        interactive=True,
        tty=True,
    )
    assert "--env" in argv
    assert "HISTFILE=/dev/null" in argv
    assert "PROMPT_COMMAND=printf marker" in argv


async def test_orphan_cleanup_removes_only_strict_terminal_namespace(
    tmp_path, monkeypatch
):
    runtime = tmp_path / "podman"
    runtime.write_text("test runtime", encoding="utf-8")
    runtime.chmod(0o755)
    monkeypatch.setattr(ContainerSandboxRunner, "_trusted_runtime_paths", (runtime,))
    runner = ContainerSandboxRunner(runtime=str(runtime))
    removed: list[str] = []
    health_checks = 0

    async def capture(*arguments):
        nonlocal health_checks
        if arguments == ("--version",):
            health_checks += 1
            return "podman version 4.9.3", "", 0
        if arguments == ("ps", "--all", "--format", "{{.Names}}"):
            return (
                "nebula-terminal-good123\n"
                "nebula-exec-preserve\n"
                "nebula-terminal-bad/name\n"
                "customer-container\n",
                "",
                0,
            )
        raise AssertionError(f"unexpected runtime arguments: {arguments!r}")

    async def remove(name):
        removed.append(name)

    monkeypatch.setattr(runner, "_capture", capture)
    monkeypatch.setattr(runner, "_force_remove", remove)
    (await runner.cleanup_terminal_containers())

    assert health_checks == 2
    assert removed == ["nebula-terminal-good123"]


async def test_verified_terminal_removal_rejects_a_surviving_container(
    tmp_path, monkeypatch
):
    runtime = tmp_path / "podman"
    runtime.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = rm ]; then exit 0; fi\n'
        "if [ \"$1\" = ps ]; then printf 'nebula-terminal-survivor\\n'; exit 0; fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    runtime.chmod(0o755)
    monkeypatch.setattr(ContainerSandboxRunner, "_trusted_runtime_paths", (runtime,))
    runner = ContainerSandboxRunner(runtime=str(runtime))

    with pytest.raises(SandboxUnavailable, match="remains after removal"):
        (await runner._force_remove("nebula-terminal-survivor", require_removed=True))


async def test_orphan_cleanup_revalidates_again_before_removal(tmp_path, monkeypatch):
    runtime = tmp_path / "podman"
    runtime.write_text("test runtime", encoding="utf-8")
    runtime.chmod(0o755)
    monkeypatch.setattr(ContainerSandboxRunner, "_trusted_runtime_paths", (runtime,))
    runner = ContainerSandboxRunner(runtime=str(runtime))
    health_checks = 0
    removed: list[str] = []

    async def capture(*arguments):
        nonlocal health_checks
        if arguments == ("--version",):
            health_checks += 1
            if health_checks == 1:
                return "podman version 4.9.3", "", 0
            return "", "Podman became unavailable", 1
        if arguments == ("ps", "--all", "--format", "{{.Names}}"):
            return "nebula-terminal-orphan\n", "", 0
        raise AssertionError(f"unexpected runtime arguments: {arguments!r}")

    async def remove(name):
        removed.append(name)

    monkeypatch.setattr(runner, "_capture", capture)
    monkeypatch.setattr(runner, "_force_remove", remove)
    (await runner.cleanup_terminal_containers())

    assert health_checks == 2
    assert removed == []


@pytest.mark.parametrize(
    "access,expected_suffix",
    [
        (SandboxWorkspaceAccess.NONE, None),
        (SandboxWorkspaceAccess.READ, ",readonly=true"),
        (SandboxWorkspaceAccess.WRITE, ""),
    ],
)
@pytest.mark.parametrize("runtime", ["/usr/bin/docker", "/usr/bin/podman"])
def test_workspace_mount_is_omitted_or_scoped_by_declared_access(
    tmp_path, runtime, access, expected_suffix
):
    runner = ContainerSandboxRunner(runtime=runtime)
    request = _request(tmp_path, workspace_access=access)
    workspace = runner._validate(request)
    argv = runner._argv(request, workspace)
    mounts = [argument for argument in argv if argument.startswith("--mount=")]

    if expected_suffix is None:
        assert workspace is None
        assert mounts == []
        assert "--workdir=/tmp" in argv
    else:
        assert workspace == tmp_path.resolve()
        assert mounts == [
            f"--mount=type=bind,src={tmp_path.resolve()},dst=/workspace{expected_suffix}"
        ]
        assert "--workdir=/workspace" in argv


def test_runner_rejects_unpinned_images_secrets_and_unapproved_networks(tmp_path):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    with pytest.raises(SandboxError, match="pinned"):
        runner._validate(_request(tmp_path, image="registry.invalid/latest"))
    with pytest.raises(SandboxError, match="OPENAI_API_KEY"):
        runner._validate(
            _request(tmp_path, environment={"OPENAI_API_KEY": "must-not-pass"})
        )
    with pytest.raises(SandboxUnavailable, match="egress-enforced"):
        runner._validate(
            _request(
                tmp_path,
                network=SandboxNetwork.SCOPED,
                network_name="ordinary-bridge",
            )
        )


def test_runtime_discovery_ignores_ambient_path_and_accepts_explicit_absolute_path(
    tmp_path, monkeypatch
):
    trusted = tmp_path / "trusted" / "podman"
    trusted.parent.mkdir()
    trusted.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    trusted.chmod(0o755)
    untrusted = tmp_path / "untrusted"
    untrusted.mkdir()
    (untrusted / "docker").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (untrusted / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(untrusted))
    monkeypatch.delenv("NEBULA_V3_CONTAINER_RUNTIME", raising=False)
    monkeypatch.setattr(ContainerSandboxRunner, "_trusted_runtime_paths", (trusted,))

    assert ContainerSandboxRunner().runtime == str(trusted)
    assert ContainerSandboxRunner(runtime=str(trusted)).runtime == str(trusted)
    with pytest.raises(ValueError, match="absolute path"):
        ContainerSandboxRunner(runtime="docker")
    with pytest.raises(ValueError, match="docker or podman"):
        ContainerSandboxRunner(runtime=str(tmp_path / "other"))


def test_runner_profiles_require_supported_explicit_runtime_combinations():
    with pytest.raises(ValidationError, match="absolute path"):
        RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="podman",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
        )
    with pytest.raises(ValidationError, match="podman_machine"):
        RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="/usr/bin/podman",
            platform=RunnerPlatform.MACOS,
            isolation_mode=RunnerIsolationMode.DOCKER_DESKTOP_VM,
        )
    with pytest.raises(ValidationError, match="must match"):
        RunnerProfile(
            runtime_type=ContainerRuntimeType.DOCKER,
            executable="/usr/bin/podman",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
        )
    with pytest.raises(ValidationError, match="local absolute Unix socket"):
        RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="/usr/bin/podman",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
            socket="ssh://runner.example/run/podman.sock",
        )


async def test_linux_rootless_podman_profile_is_certified(monkeypatch):
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="/usr/bin/podman",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
        )
    )

    async def capture(*arguments):
        assert arguments == ("--version",)
        return "podman version 4.9.3", "", 0

    monkeypatch.setattr(runner, "_capture", capture)
    available, detail = await runner.available()
    assert available is True
    assert "rootless Podman" in detail


async def test_linux_rootless_podman_socket_is_certified(monkeypatch):
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="/usr/bin/podman",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
            socket="unix:///run/user/1001/podman/podman.sock",
        )
    )

    async def capture_health():
        return "true|linux", "", 0

    monkeypatch.setattr(runner, "_capture_podman_health", capture_health)
    available, detail = await runner.available()
    assert available is True
    assert "local rootless Podman" in detail
    assert runner._runtime_argv() == [
        "/usr/bin/podman",
        "--url",
        "unix:///run/user/1001/podman/podman.sock",
    ]


async def test_linux_podman_named_connection_rejects_remote_ssh(monkeypatch):
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="/usr/bin/podman",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
            context="remote-lab",
        )
    )

    async def capture_connections():
        return (
            "remote-lab|ssh://runner.example/run/podman.sock",
            "",
            0,
        )

    monkeypatch.setattr(runner, "_capture_podman_connections", capture_connections)
    available, detail = await runner.available()
    assert available is False
    assert "local Unix socket" in detail


async def test_linux_podman_named_connection_accepts_local_unix_socket(monkeypatch):
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="/usr/bin/podman",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
            context="nebula-ci",
        )
    )

    async def capture_connections():
        return (
            "nebula-ci|unix:///run/user/1001/podman/podman.sock",
            "",
            0,
        )

    async def capture_health():
        return "true|linux", "", 0

    monkeypatch.setattr(runner, "_capture_podman_connections", capture_connections)
    monkeypatch.setattr(runner, "_capture_podman_health", capture_health)
    available, detail = await runner.available()
    assert available is True
    assert "local rootless Podman" in detail


async def test_linux_podman_named_connection_reports_local_catalog_miss(monkeypatch):
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="/usr/bin/podman",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
            context="nebula-ci",
        )
    )

    async def capture_connections():
        return "other-local|unix:///run/user/1001/podman/podman.sock", "", 0

    monkeypatch.setattr(runner, "_capture_podman_connections", capture_connections)
    available, detail = await runner.available()
    assert available is False
    assert "'nebula-ci' was not found" in detail
    assert "available: other-local" in detail


async def test_linux_docker_rejects_remote_context_and_ambient_tcp_endpoint(
    monkeypatch,
):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.DOCKER,
            executable="/usr/bin/docker",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
            context="nebula-local",
        )
    )

    async def remote_context(*arguments):
        assert arguments[:2] == ("context", "inspect")
        return '[{"Endpoints":{"docker":{"Host":"tcp://runner.example:2376"}}}]', "", 0

    monkeypatch.setattr(runner, "_capture", remote_context)
    available, detail = await runner.available()
    assert available is False
    assert "local absolute Unix socket" in detail

    monkeypatch.setenv("DOCKER_HOST", "tcp://runner.example:2376")
    available, detail = await runner.available()
    assert available is False
    assert "remote TCP/SSH" in detail


async def test_local_rootless_docker_profile_is_certified(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.DOCKER,
            executable="/usr/bin/docker",
            platform=RunnerPlatform.LINUX,
            isolation_mode=RunnerIsolationMode.LINUX_ROOTLESS,
        )
    )

    async def capture(*arguments):
        if arguments[0] == "context":
            return (
                '[{"Endpoints":{"docker":{"Host":"unix:///run/user/1000/docker.sock"}}}]',
                "",
                0,
            )
        return '{"OSType":"linux","SecurityOptions":["name=rootless"]}', "", 0

    monkeypatch.setattr(runner, "_capture", capture)
    available, detail = await runner.available()
    assert available is True
    assert "rootless Docker" in detail


async def test_macos_docker_desktop_vm_requires_local_linux_desktop(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.DOCKER,
            executable="/usr/local/bin/docker",
            platform=RunnerPlatform.MACOS,
            isolation_mode=RunnerIsolationMode.DOCKER_DESKTOP_VM,
            context="desktop-linux",
        )
    )

    async def capture(*arguments):
        if arguments[0] == "context":
            return (
                '[{"Endpoints":{"docker":{"Host":"unix:///Users/me/.docker/run/docker.sock"}}}]',
                "",
                0,
            )
        return '{"OSType":"linux","OperatingSystem":"Docker Desktop"}', "", 0

    monkeypatch.setattr(runner, "_capture", capture)
    available, detail = await runner.available()
    assert available is True
    assert "Docker Desktop VM" in detail
    assert runner._runtime_argv() == [
        "/usr/local/bin/docker",
        "--context",
        "desktop-linux",
    ]


async def test_macos_podman_machine_requires_running_rootless_loopback_connection(
    monkeypatch,
):
    monkeypatch.delenv("CONTAINER_HOST", raising=False)
    runner = ContainerSandboxRunner(
        profile=RunnerProfile(
            runtime_type=ContainerRuntimeType.PODMAN,
            executable="/opt/homebrew/bin/podman",
            platform=RunnerPlatform.MACOS,
            isolation_mode=RunnerIsolationMode.PODMAN_MACHINE,
            machine_name="podman-machine-default",
        )
    )

    async def capture(*arguments, include_context=True):
        if arguments[0] == "machine":
            assert include_context is True
            return '[{"State":"running","Rootful":false}]', "", 0
        raise AssertionError(f"unexpected runtime arguments: {arguments!r}")

    async def capture_connections():
        return (
            "podman-machine-default|ssh://core@127.0.0.1:51234/run/user/501/podman.sock",
            "",
            0,
        )

    async def capture_health():
        return "true|linux", "", 0

    monkeypatch.setattr(runner, "_capture", capture)
    monkeypatch.setattr(runner, "_capture_podman_connections", capture_connections)
    monkeypatch.setattr(runner, "_capture_podman_health", capture_health)
    available, detail = await runner.available()
    assert available is True
    assert "Podman Machine" in detail
    assert runner._runtime_argv() == [
        "/opt/homebrew/bin/podman",
        "--connection",
        "podman-machine-default",
    ]


def test_parser_and_local_tool_contracts_are_networkless_and_read_only(tmp_path):
    with pytest.raises(ValidationError, match="cannot write"):
        _request(
            tmp_path,
            execution_kind=SandboxExecutionKind.PARSER,
            workspace_access=SandboxWorkspaceAccess.WRITE,
        )
    with pytest.raises(ValidationError, match="must use network=none"):
        _request(
            tmp_path,
            execution_kind=SandboxExecutionKind.PARSER,
            network=SandboxNetwork.SCOPED,
            network_name="legacy",
        )


async def test_network_execution_requires_rules_and_certified_per_invocation_helper(
    tmp_path, monkeypatch
):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")

    async def healthy():
        return True, "test runner"

    monkeypatch.setattr(runner, "available", healthy)
    request = _request(
        tmp_path,
        network=SandboxNetwork.SCOPED,
        execution_kind=SandboxExecutionKind.NETWORK_TOOL,
        egress_rules=[EgressRule(address="10.20.30.40", ports=[443, 80, 443])],
        pinned_hosts={"target.example.test": "10.20.30.40"},
    )
    assert request.egress_rules[0].ports == [80, 443]
    with pytest.raises(SandboxUnavailable, match="certified per-invocation"):
        (await runner.run(request))


async def test_actual_workspace_execution_requires_configured_roots(
    tmp_path, monkeypatch
):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")

    async def healthy():
        return True, "test runner"

    monkeypatch.setattr(runner, "available", healthy)
    with pytest.raises(SandboxUnavailable, match="configured workspace roots"):
        (
            await runner.run(
                _request(
                    tmp_path,
                    workspace_access=SandboxWorkspaceAccess.READ,
                )
            )
        )


def test_egress_helper_requires_digest_and_absolute_executable():
    with pytest.raises(ValueError, match="sha256"):
        ContainerEgressController(helper_image="example.invalid/helper:latest")
    with pytest.raises(ValueError, match="absolute"):
        ContainerEgressController(
            helper_image="example.invalid/helper@sha256:" + "b" * 64,
            helper_executable="helper",
        )


async def test_egress_helper_creates_one_filtered_namespace_and_cleans_it_up(
    tmp_path, monkeypatch
):
    calls = []

    class FakeProcess:
        def __init__(self, *, ready=False):
            self.returncode = None
            self.stdout = asyncio.StreamReader() if ready else None
            if self.stdout is not None:
                self.stdout.feed_data(b"READY\n")

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9
            if self.stdout is not None:
                self.stdout.feed_eof()

    async def create_process(*argv, **kwargs):
        calls.append((list(argv), kwargs))
        return FakeProcess(ready=len(calls) == 1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    controller = ContainerEgressController(
        helper_image="example.invalid/helper@sha256:" + "b" * 64
    )
    request = _request(
        tmp_path,
        network=SandboxNetwork.SCOPED,
        execution_kind=SandboxExecutionKind.NETWORK_TOOL,
        egress_rules=[
            EgressRule(address="10.20.30.40", ports=[443]),
            EgressRule(address="2001:db8::1", ports=[8443]),
        ],
        pinned_hosts={
            "target.example.test": "10.20.30.40",
            "v6.example.test": "2001:db8::1",
        },
    )

    async def scenario():
        lease = await controller.acquire(
            runtime_argv=["/usr/bin/podman"],
            runtime_environment={"HOME": "/tmp/home"},
            request=request,
            container_name="nebula-call",
            seccomp_profile=None,
        )
        assert lease.network_mode == "container:nebula-call-egress"
        await lease.close()

    (await scenario())
    helper_argv = calls[0][0]
    assert "--network=bridge" in helper_argv
    assert "--cap-add=NET_ADMIN" in helper_argv
    assert "--add-host=target.example.test:10.20.30.40" in helper_argv
    assert "--add-host=v6.example.test:[2001:db8::1]" in helper_argv
    assert "--allow" in helper_argv
    assert "tcp://10.20.30.40:443" in helper_argv
    assert "tcp://[2001:db8::1]:8443" in helper_argv
    assert not any(value.startswith("--mount=") for value in helper_argv)
    assert calls[1][0][-3:] == ["stop", "--time=0", "nebula-call-egress"]


async def test_vpn_profile_is_streamed_to_privileged_namespace_without_argv_exposure(
    tmp_path, monkeypatch
):
    calls = []
    written = bytearray()

    class FakeInput:
        def write(self, value):
            written.extend(value)

        async def drain(self):
            return None

        def close(self):
            return None

    class FakeProcess:
        returncode = None

        def __init__(self, ready=False):
            self.stdout = asyncio.StreamReader() if ready else None
            self.stdin = FakeInput() if ready else None
            if self.stdout is not None:
                self.stdout.feed_data(
                    b"WARNING: IPv4 forwarding is disabled. Networking will not work.\n"
                    b"READY\n"
                )

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    async def create_process(*argv, **kwargs):
        calls.append((list(argv), kwargs))
        return FakeProcess(ready=len(calls) == 1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    controller = ContainerEgressController(
        helper_image="example.invalid/helper@sha256:" + "b" * 64
    )

    async def scenario():
        lease = await controller.acquire(
            runtime_argv=["/usr/bin/podman"],
            runtime_environment={"HOME": "/tmp/home"},
            request=_request(
                tmp_path,
                network=SandboxNetwork.SCOPED,
                execution_kind=SandboxExecutionKind.NETWORK_TOOL,
                egress_rules=[EgressRule(address="203.0.113.1", ports=[443])],
            ),
            container_name="nebula-vpn",
            seccomp_profile=None,
            vpn_config="client\ndev tun0\nsecret material\n",
        )
        await lease.close()

    (await scenario())
    helper_argv = calls[0][0]
    assert "--device=/dev/net/tun" in helper_argv
    assert "--vpn-stdin" in helper_argv
    assert "secret material" not in " ".join(helper_argv)
    assert written == b"client\ndev tun0\nsecret material\n"


async def test_failed_egress_helper_is_removed_after_bounded_startup_error(
    tmp_path, monkeypatch
):
    calls = []

    class FakeProcess:
        returncode = None

        def __init__(self, *, helper=False):
            self.stdout = asyncio.StreamReader() if helper else None
            self.stdin = None
            if self.stdout is not None:
                self.stdout.feed_data(b"RuntimeError: OpenVPN exited before ready\n")
                self.stdout.feed_eof()

        async def wait(self):
            self.returncode = 1
            return 1

        def kill(self):
            self.returncode = -9

    async def create_process(*argv, **kwargs):
        calls.append((list(argv), kwargs))
        return FakeProcess(helper=len(calls) == 1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    controller = ContainerEgressController(
        helper_image="example.invalid/helper@sha256:" + "b" * 64
    )

    async def scenario():
        with pytest.raises(SandboxUnavailable, match="OpenVPN exited before ready"):
            await controller.acquire(
                runtime_argv=["/usr/bin/podman"],
                runtime_environment={"HOME": "/tmp/home"},
                request=_request(
                    tmp_path,
                    network=SandboxNetwork.SCOPED,
                    execution_kind=SandboxExecutionKind.NETWORK_TOOL,
                    egress_rules=[EgressRule(address="203.0.113.1", ports=[443])],
                ),
                container_name="nebula-failed-egress",
                seccomp_profile=None,
            )

    (await scenario())
    assert calls[1][0][-3:] == ["rm", "--force", "nebula-failed-egress-egress"]


async def test_vpn_terminal_uses_fail_closed_namespace_and_publishes_on_owner(
    tmp_path, monkeypatch
):
    calls = []
    written = bytearray()

    class FakeInput:
        def write(self, value):
            written.extend(value)

        async def drain(self):
            return None

        def close(self):
            return None

    class FakeProcess:
        returncode = None

        def __init__(self, ready=False):
            self.stdout = asyncio.StreamReader() if ready else None
            self.stdin = FakeInput() if ready else None
            if self.stdout is not None:
                self.stdout.feed_data(b"READY\n")

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    async def create_process(*argv, **kwargs):
        calls.append((list(argv), kwargs))
        return FakeProcess(ready=len(calls) == 1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    controller = ContainerEgressController(
        helper_image="example.invalid/helper@sha256:" + "b" * 64
    )
    request = _request(
        tmp_path,
        network=SandboxNetwork.VPN,
        execution_kind=SandboxExecutionKind.HUMAN_TERMINAL,
        container_user=SandboxContainerUser.ROOT,
        root_filesystem=SandboxRootFilesystem.WRITABLE,
        published_ports=[SandboxPublishedPort(port=8080)],
    )

    async def scenario():
        lease = await controller.acquire(
            runtime_argv=["/usr/bin/podman"],
            runtime_environment={"HOME": "/tmp/home"},
            request=request,
            container_name="nebula-terminal-vpn",
            seccomp_profile=None,
            vpn_config="client\ndev tun0\nsecret material\n",
        )
        await lease.close()

    (await scenario())
    helper_argv = calls[0][0]
    image_index = helper_argv.index("example.invalid/helper@sha256:" + "b" * 64)
    assert "--device=/dev/net/tun" in helper_argv[:image_index]
    assert "--publish=127.0.0.1:8080:8080/tcp" in helper_argv[:image_index]
    assert helper_argv[image_index + 1 :] == [
        "serve",
        "--vpn-stdin",
        "--vpn-unrestricted",
    ]
    assert written == b"client\ndev tun0\nsecret material\n"


async def test_egress_helper_creates_loopback_only_namespace_without_external_network(
    monkeypatch,
):
    calls = []

    class FakeProcess:
        def __init__(self, *, ready=False):
            self.returncode = None
            self.stdout = asyncio.StreamReader() if ready else None
            if self.stdout is not None:
                self.stdout.feed_data(b"READY\n")

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9
            if self.stdout is not None:
                self.stdout.feed_eof()

    async def create_process(*argv, **kwargs):
        calls.append((list(argv), kwargs))
        return FakeProcess(ready=len(calls) == 1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    controller = ContainerEgressController(
        helper_image="example.invalid/helper@sha256:" + "b" * 64
    )

    async def scenario():
        lease = await controller.acquire_loopback(
            runtime_argv=["/usr/bin/podman"],
            runtime_environment={"HOME": "/tmp/home"},
            container_name="nebula-debug",
            seccomp_profile=None,
        )
        assert lease.network_mode == "container:nebula-debug-egress"
        assert lease.enabled is False
        await lease.close()

    (await scenario())
    helper_argv = calls[0][0]
    assert "--network=none" in helper_argv
    assert "--network=bridge" not in helper_argv
    assert "--cap-add=NET_ADMIN" in helper_argv
    assert helper_argv[-1] == "loopback"
    assert not any(value.startswith("--add-host=") for value in helper_argv)
    assert calls[1][0][-3:] == ["stop", "--time=0", "nebula-debug-egress"]


async def test_human_terminal_verified_podman_cache_makes_no_registry_or_build_request(
    monkeypatch,
):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    preparer = ContainerImagePreparer(
        runner=runner,
        platform="linux/amd64",
        source_reference="docker.io/kalilinux/kali-rolling:latest",
        expected_repository="docker.io/kalilinux/kali-rolling",
    )
    calls = []

    async def available():
        return True, "healthy"

    async def runtime_command(*arguments, timeout_seconds):
        calls.append((arguments, timeout_seconds))
        if arguments[0] == "run":
            return _security_tool_manifest(), "", 0
        if arguments[2] == "docker.io/kalilinux/kali-rolling:latest":
            return (
                '{"RepoDigests":["kalilinux/kali-rolling@sha256:'
                + "e" * 64
                + '"],"Os":"linux","Architecture":"amd64"}',
                "",
                0,
            )
        return (
            '{"Id":"'
            + "d" * 64
            + '","Os":"linux","Architecture":"amd64","Config":{"Labels":{'
            + '"org.nebula.human-terminal.base":"docker.io/kalilinux/kali-rolling@sha256:'
            + "e" * 64
            + '","org.nebula.human-terminal.profile":"kali-linux-headless",'
            + '"org.nebula.human-terminal.recipe":"v11"}}}',
            "",
            0,
        )

    monkeypatch.setattr(runner, "available", available)
    monkeypatch.setattr(preparer, "_runtime_command", runtime_command)
    image = await preparer.prepare()

    assert [call[0][0] for call in calls] == ["image", "image", "run", "run"]
    assert all("pull" not in call[0] and "build" not in call[0] for call in calls)
    assert image.base_resolved_reference == (
        "docker.io/kalilinux/kali-rolling@sha256:" + "e" * 64
    )
    assert image.base_digest == "sha256:" + "e" * 64
    assert image.resolved_reference == "sha256:" + "d" * 64
    assert image.digest == "sha256:" + "d" * 64
    assert image.installed_packages == (
        "kali-linux-headless",
        "iputils-ping",
        "python3",
        "python3-debugpy",
        "python3-venv",
        "python3-pip",
        "python3-ipykernel",
        "python3-jupyter-client",
        "ripgrep",
        "git",
        "curl",
        "cron",
        "openvpn",
    )
    assert image.security_tools == ("hashcat", "nmap")
    assert image.security_tool_provenance == (
        ("hashcat", ("hashcat",)),
        ("nmap", ("nmap",)),
    )
    assert image.refreshed is False
    assert image.configured_user == ""
    assert "no registry request" in image.detail


@pytest.mark.parametrize(
    ("stdout", "stderr", "return_code", "message"),
    [
        ("", "manifest missing", 1, "manifest is unavailable"),
        ("not-json", "", 0, "invalid JSON"),
        (
            json.dumps(
                {
                    "schema": "nebula.kali-security-tools/v1",
                    "packages": ["nmap"],
                    "tools": ["../nmap"],
                    "provenance": {"../nmap": ["nmap"]},
                }
            ),
            "",
            0,
            "tool names are invalid",
        ),
    ],
)
async def test_human_terminal_rejects_missing_malformed_or_unsafe_tool_manifests(
    monkeypatch, stdout, stderr, return_code, message
):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    preparer = ContainerImagePreparer(
        runner=runner,
        platform="linux/amd64",
        source_reference="docker.io/kalilinux/kali-rolling:latest",
        expected_repository="docker.io/kalilinux/kali-rolling",
    )

    async def runtime_command(*arguments, timeout_seconds):
        assert arguments[:4] == (
            "run",
            "--rm",
            "--network=none",
            "--entrypoint=/bin/cat",
        )
        assert timeout_seconds == 30
        return stdout, stderr, return_code

    monkeypatch.setattr(preparer, "_runtime_command", runtime_command)
    with pytest.raises(SandboxUnavailable, match=message):
        (await preparer._security_tool_manifest("sha256:" + "d" * 64))


async def test_human_terminal_cold_preparation_pulls_builds_and_verifies(
    monkeypatch, notebook_build_resources
):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    progress = []

    async def on_progress(detail):
        progress.append(detail)

    preparer = ContainerImagePreparer(
        runner=runner,
        platform="linux/amd64",
        source_reference="docker.io/kalilinux/kali-rolling:latest",
        expected_repository="docker.io/kalilinux/kali-rolling",
        on_progress=on_progress,
    )
    calls = []
    dockerfiles = []
    base_present = False
    derived_present = False

    async def available():
        return True, "healthy"

    async def runtime_command(*arguments, timeout_seconds):
        nonlocal base_present, derived_present
        calls.append((arguments, timeout_seconds))
        if arguments[0] == "pull":
            base_present = True
            return "pulled", "", 0
        if arguments[0] == "build":
            dockerfiles.append(
                (Path(arguments[-1]) / "Dockerfile").read_text(encoding="utf-8")
            )
            derived_present = True
            return "built", "", 0
        if arguments[0] == "run":
            return _security_tool_manifest(), "", 0
        if arguments[2] == "docker.io/kalilinux/kali-rolling:latest":
            if not base_present:
                return "", "not found", 1
            return (
                '{"RepoDigests":["kalilinux/kali-rolling@sha256:'
                + "e" * 64
                + '"],"Os":"linux","Architecture":"amd64"}',
                "",
                0,
            )
        if not derived_present:
            return "", "not found", 1
        return (
            '{"Id":"sha256:'
            + "d" * 64
            + '","Os":"linux","Architecture":"amd64","Config":{"Labels":{'
            + '"org.nebula.human-terminal.base":"docker.io/kalilinux/kali-rolling@sha256:'
            + "e" * 64
            + '","org.nebula.human-terminal.profile":"kali-linux-headless",'
            + '"org.nebula.human-terminal.recipe":"v11"}}}',
            "",
            0,
        )

    monkeypatch.setattr(runner, "available", available)
    monkeypatch.setattr(preparer, "_runtime_command", runtime_command)
    image = await preparer.prepare()

    assert [call[0][0] for call in calls] == [
        "image",
        "pull",
        "image",
        "image",
        "build",
        "image",
        "run",
        "run",
    ]
    assert image.refreshed is True
    assert image.base_digest == "sha256:" + "e" * 64
    assert image.digest == "sha256:" + "d" * 64
    assert progress == [
        "Checking Docker and the local Kali image cache.",
        "Downloading the official Kali base image.",
        "Verifying the downloaded Kali base image.",
        "Building the Kali runtime and installing its tools.",
        "Verifying the Kali runtime, tools, and metadata.",
    ]
    build = next(call for call in calls if call[0][0] == "build")
    assert build[0][1] == "--platform=linux/amd64"
    assert build[0][2] == "--pull=false"
    assert build[0][3] == "--quiet"
    assert build[0][4:6] == ("--memory=4096m", "--memory-swap=4096m")
    assert build[0][6].startswith("--tag=localhost/nebula-kali-headless:v11-")
    assert "FROM docker.io/kalilinux/kali-rolling@sha256:" + "e" * 64 in dockerfiles[0]
    assert "apt-get install -y kali-linux-headless iputils-ping" in dockerfiles[0]
    assert "COPY egress_helper.py /usr/local/bin/nebula-egress" in dockerfiles[0]
    assert (
        "COPY public_ip_update.py /usr/local/lib/nebula-public-ip-update"
        in dockerfiles[0]
    )
    assert "COPY public_ip.cron /etc/cron.d/nebula-public-ip" in dockerfiles[0]
    assert "cron" in dockerfiles[0]
    assert "setcap -r /usr/lib/nmap/nmap" in dockerfiles[0]
    assert 'test -z "$(getcap /usr/lib/nmap/nmap)"' in dockerfiles[0]
    assert "ENV NMAP_UNPRIVILEGED=1" in dockerfiles[0]
    assert 'APT::Sandbox::User "root";' in dockerfiles[0]
    assert "nebula-kali-tool-inventory.py" in dockerfiles[0]


async def test_human_terminal_cold_pull_failure_can_be_retried(
    monkeypatch, notebook_build_resources
):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    preparer = ContainerImagePreparer(
        runner=runner,
        platform="linux/amd64",
        source_reference="docker.io/kalilinux/kali-rolling:latest",
        expected_repository="docker.io/kalilinux/kali-rolling",
    )
    pull_attempts = 0
    base_present = False
    derived_present = False

    async def available():
        return True, "healthy"

    async def runtime_command(*arguments, timeout_seconds):
        nonlocal pull_attempts, base_present, derived_present
        del timeout_seconds
        if arguments[0] == "pull":
            pull_attempts += 1
            if pull_attempts == 1:
                return "", "registry unavailable", 1
            base_present = True
            return "pulled", "", 0
        if arguments[0] == "build":
            derived_present = True
            return "built", "", 0
        if arguments[0] == "run":
            return _security_tool_manifest(), "", 0
        if arguments[2] == "docker.io/kalilinux/kali-rolling:latest":
            if not base_present:
                return "", "not found", 1
            return (
                '{"RepoDigests":["kalilinux/kali-rolling@sha256:'
                + "e" * 64
                + '"],"Os":"linux","Architecture":"amd64"}',
                "",
                0,
            )
        if not derived_present:
            return "", "not found", 1
        return (
            '{"Id":"sha256:'
            + "d" * 64
            + '","Os":"linux","Architecture":"amd64","Config":{"Labels":{'
            + '"org.nebula.human-terminal.base":"docker.io/kalilinux/kali-rolling@sha256:'
            + "e" * 64
            + '","org.nebula.human-terminal.profile":"kali-linux-headless",'
            + '"org.nebula.human-terminal.recipe":"v11"}}}',
            "",
            0,
        )

    monkeypatch.setattr(runner, "available", available)
    monkeypatch.setattr(preparer, "_runtime_command", runtime_command)

    with pytest.raises(SandboxUnavailable, match="registry unavailable"):
        (await preparer.prepare())
    image = await preparer.prepare()

    assert pull_attempts == 2
    assert image.refreshed is True
    assert image.digest == "sha256:" + "d" * 64


async def test_human_terminal_digest_source_must_match_release_pin(monkeypatch):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    source = "docker.io/kalilinux/kali-rolling@sha256:" + "e" * 64
    preparer = ContainerImagePreparer(
        runner=runner,
        platform="linux/amd64",
        source_reference=source,
        expected_repository="docker.io/kalilinux/kali-rolling",
    )
    pulls = 0

    async def available():
        return True, "healthy"

    async def runtime_command(*arguments, timeout_seconds):
        nonlocal pulls
        del timeout_seconds
        if arguments[0] == "pull":
            pulls += 1
            assert arguments[-1] == source
            return "pulled", "", 0
        return (
            '{"RepoDigests":["docker.io/kalilinux/kali-rolling@sha256:'
            + "f" * 64
            + '"],"Os":"linux","Architecture":"amd64"}',
            "",
            0,
        )

    monkeypatch.setattr(runner, "available", available)
    monkeypatch.setattr(preparer, "_runtime_command", runtime_command)

    with pytest.raises(SandboxUnavailable, match="release-pinned"):
        (await preparer.prepare())
    assert pulls == 1


def test_human_terminal_source_cannot_cross_the_expected_repository():
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    with pytest.raises(ValueError, match="expected official repository"):
        ContainerImagePreparer(
            runner=runner,
            platform="linux/amd64",
            source_reference="attacker.invalid/kali:latest",
            expected_repository="docker.io/kalilinux/kali-rolling",
        )


async def test_human_terminal_image_rejects_unproven_repository(monkeypatch):
    runner = ContainerSandboxRunner(runtime="/usr/bin/docker")
    preparer = ContainerImagePreparer(
        runner=runner,
        platform="linux/amd64",
        source_reference="docker.io/kalilinux/kali-rolling:latest",
        expected_repository="docker.io/kalilinux/kali-rolling",
    )

    async def available():
        return True, "healthy"

    async def runtime_command(*arguments, timeout_seconds):
        del timeout_seconds
        if arguments[0] == "pull":
            return "", "", 0
        return (
            '{"RepoDigests":["attacker.invalid/kali@sha256:'
            + "f" * 64
            + '"],"Os":"linux","Architecture":"amd64","Config":{"User":""}}',
            "",
            0,
        )

    monkeypatch.setattr(runner, "available", available)
    monkeypatch.setattr(preparer, "_runtime_command", runtime_command)
    with pytest.raises(SandboxUnavailable, match="official repository"):
        (await preparer.prepare())


async def test_egress_helper_is_removed_when_readiness_wait_is_cancelled(
    tmp_path, monkeypatch
):
    calls = []
    killed = []

    class FakeProcess:
        returncode = None

        def __init__(self, *, helper=False):
            # A helper that never prints READY and never closes stdout keeps
            # the readiness wait pending until the execution is cancelled.
            self.stdout = asyncio.StreamReader() if helper else None
            self.stdin = None

        async def wait(self):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

        def kill(self):
            killed.append(True)
            self.returncode = -9
            if self.stdout is not None:
                self.stdout.feed_eof()

    async def create_process(*argv, **kwargs):
        calls.append((list(argv), kwargs))
        return FakeProcess(helper=len(calls) == 1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    controller = ContainerEgressController(
        helper_image="example.invalid/helper@sha256:" + "b" * 64,
        readiness_timeout_seconds=30,
    )

    async def scenario():
        task = asyncio.create_task(
            controller.acquire(
                runtime_argv=["/usr/bin/podman"],
                runtime_environment={"HOME": "/tmp/home"},
                request=_request(
                    tmp_path,
                    network=SandboxNetwork.SCOPED,
                    execution_kind=SandboxExecutionKind.NETWORK_TOOL,
                    egress_rules=[EgressRule(address="203.0.113.1", ports=[443])],
                ),
                container_name="nebula-cancelled-egress",
                seccomp_profile=None,
            )
        )
        await asyncio.sleep(0.05)
        assert len(calls) == 1 and not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    (await scenario())
    assert killed == [True]
    assert len(calls) == 2
    assert calls[1][0][-3:] == ["rm", "--force", "nebula-cancelled-egress-egress"]


async def test_a_vpn_helper_gets_time_for_its_tunnel_and_the_right_transport(tmp_path):
    received = tmp_path / "received.ovpn"
    runtime = tmp_path / "runtime.sh"
    runtime.write_text(
        "#!/bin/sh\n"
        '[ "$1" = run ] || exit 0\n'
        f"cat > {received}\nsleep 1\necho READY\nexec sleep 30\n"
    )
    runtime.chmod(0o755)
    controller = ContainerEgressController(
        helper_image="example.invalid/helper@sha256:" + "b" * 64,
        readiness_timeout_seconds=0.2,
    )
    lease = await controller.acquire(
        runtime_argv=[str(runtime)],
        runtime_environment={"PATH": os.environ["PATH"]},
        request=_request(
            tmp_path,
            network=SandboxNetwork.SCOPED,
            execution_kind=SandboxExecutionKind.NETWORK_TOOL,
            egress_rules=[EgressRule(address="203.0.113.1", ports=[443])],
        ),
        container_name="nebula-synthetic-vpn",
        seccomp_profile=None,
        vpn_config="client\nproto udp\nremote vpn.example.test 443 tcp\n",
    )
    lease.process.kill()
    await lease.close()
    assert received.read_text() == ("client\nproto tcp\nremote vpn.example.test 443\n")


async def test_run_stream_cancelled_while_feeding_stdin_removes_container_and_lease(
    tmp_path, monkeypatch
):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")
    events: list[str] = []

    async def healthy():
        return True, "test runner"

    async def remove(name):
        events.append(f"removed:{name}")

    monkeypatch.setattr(runner, "available", healthy)
    monkeypatch.setattr(runner, "_force_remove", remove)

    class FakeLease:
        network_mode = "container:nebula-cancelled-stdin-egress"

        @property
        def enabled(self):
            return True

        async def enable(self):
            return None

        async def close(self):
            events.append("lease-closed")

    class FakeController:
        certified = True

        async def acquire(self, **kwargs):
            events.append(f"acquired:{kwargs['container_name']}")
            return FakeLease()

    runner.egress_controller = FakeController()

    class FakeStdin:
        def __init__(self, started: asyncio.Event) -> None:
            self.started = started

        def write(self, data):
            return None

        async def drain(self):
            # A worker that never reads its stdin keeps the drain pending.
            self.started.set()
            await asyncio.Event().wait()

        def close(self):
            return None

        async def wait_closed(self):
            return None

    class FakeProcess:
        def __init__(self, started: asyncio.Event) -> None:
            self.returncode = None
            self.stdin = FakeStdin(started)
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        def kill(self):
            events.append("killed")
            self.returncode = -9
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    async def scenario():
        drain_started = asyncio.Event()

        async def create_process(*argv, **kwargs):
            return FakeProcess(drain_started)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
        request = _request(
            tmp_path,
            network=SandboxNetwork.SCOPED,
            execution_kind=SandboxExecutionKind.NETWORK_TOOL,
            egress_rules=[EgressRule(address="203.0.113.1", ports=[443])],
        )
        task = asyncio.create_task(
            runner.run_stream(
                request,
                input_bytes=b"print('never read')\n",
                container_name="nebula-cancelled-stdin",
            )
        )
        await asyncio.wait_for(drain_started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    (await scenario())
    assert events == [
        "acquired:nebula-cancelled-stdin",
        "killed",
        "removed:nebula-cancelled-stdin",
        "lease-closed",
    ]


def test_a_reviewed_runs_approved_target_is_allowed_in_its_environment(tmp_path):
    runner = ContainerSandboxRunner(
        runtime="/usr/bin/podman", workspace_roots=[tmp_path]
    )
    target = {"NEBULA_TARGET": "192.0.2.10", "NEBULA_PORTS": "[443]"}
    assert runner._validate(_request(tmp_path, environment=target)) is None
    with pytest.raises(SandboxError, match="NEBULA_TOKEN"):
        runner._validate(_request(tmp_path, environment={"NEBULA_TOKEN": "x"}))


@pytest.mark.parametrize(
    ("answers", "enabled"),
    [
        (["timed out", "timed out", "ok"], True),
        (["no such container"], False),
    ],
)
async def test_enabling_network_waits_for_a_slow_tunnel(monkeypatch, answers, enabled):
    calls = []

    async def helper(*_argv, **_kwargs):
        answer = answers[len(calls)]
        calls.append(answer)
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(b"ENABLED\n" if answer == "ok" else b"")
        stderr.feed_data(
            b"RuntimeError: egress enable acknowledgement timed out\n"
            if answer == "timed out"
            else answer.encode()
        )
        stdout.feed_eof()
        stderr.feed_eof()

        async def wait():
            return 0

        return SimpleNamespace(
            stdin=None,
            stdout=stdout,
            stderr=stderr,
            returncode=0 if answer == "ok" else 1,
            wait=wait,
            kill=lambda: None,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", helper)
    lease = _ContainerEgressLease(
        network_mode="container:x",
        helper_name="x",
        runtime_argv=["podman"],
        runtime_environment={},
        process=None,
        drain_task=None,
        _enabled=False,
    )
    if enabled:
        await lease.enable()
    else:
        with pytest.raises(SandboxUnavailable, match="no such container"):
            await lease.enable()
    assert lease.enabled is enabled
    assert calls == answers


def test_workspace_path_with_double_quote_is_rejected_as_unsafe_mount(tmp_path):
    workspace = tmp_path / 'linked "folder"'
    workspace.mkdir()
    runner = ContainerSandboxRunner(
        runtime="/usr/bin/podman", workspace_roots=[tmp_path]
    )
    request = _request(
        tmp_path,
        workspace=workspace,
        workspace_access=SandboxWorkspaceAccess.READ,
    )
    with pytest.raises(SandboxError, match="safe OCI mount"):
        runner._validate(request)
    # The same folder is still fine when nothing is mounted from it.
    assert runner._validate(_request(tmp_path, workspace=workspace)) is None


pytestmark = pytest.mark.anyio


async def test_image_preparations_never_overlap_across_owners(tmp_path, monkeypatch):
    """The host, workers and CLI each hold their own preparer (issue 1700)."""

    running = most = 0
    waiting = []

    def preparer(on_progress=None):
        value = ContainerImagePreparer(
            runner=ContainerSandboxRunner(runtime="/usr/bin/podman"),
            platform="linux/amd64",
            source_reference="docker.io/kalilinux/kali-rolling:latest",
            expected_repository="docker.io/kalilinux/kali-rolling",
            lock_path=tmp_path / "kali-image.lock",
            on_progress=on_progress,
        )

        async def prepare():
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.05)
            running -= 1

        monkeypatch.setattr(value, "_prepare", prepare)
        return value

    async def progress(detail):
        waiting.append(detail)

    await asyncio.gather(*(preparer(progress).prepare() for _ in range(3)))
    assert most == 1
    assert waiting and "already running" in waiting[0]


@pytest.mark.parametrize(
    ("runtime", "expected"),
    [
        ("/usr/bin/podman", ["--memory=4096m", "--memory-swap=4096m"]),
        ("/usr/bin/docker", []),
    ],
)
async def test_image_build_runs_with_the_podman_memory_limit(
    monkeypatch, notebook_build_resources, runtime, expected
):
    runner = ContainerSandboxRunner(runtime=runtime)
    preparer = ContainerImagePreparer(
        runner=runner,
        platform="linux/amd64",
        source_reference="docker.io/kalilinux/kali-rolling:latest",
        expected_repository="docker.io/kalilinux/kali-rolling",
    )
    spawned = []

    async def spawn(*argv, **_options):
        spawned.append(argv)
        output, error = asyncio.StreamReader(), asyncio.StreamReader()
        output.feed_eof()
        error.feed_eof()

        async def wait():
            return 0

        return SimpleNamespace(stdout=output, stderr=error, returncode=0, wait=wait)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await preparer._build_derived_image("base@sha256:" + "e" * 64, "local:tag")
    assert spawned[0][:2] == (runtime, "build")
    assert [item for item in spawned[0] if item.startswith("--memory")] == expected


@pytest.mark.parametrize(
    ("error", "code", "expected"),
    [
        ("", 0, True),
        ("Error: sha256:dd: image not known", 125, False),
        ("Error response from daemon: No such image: sha256:dd", 1, False),
        ("Cannot connect to the Docker daemon", 1, None),
    ],
)
async def test_image_presence_separates_missing_from_unreadable(
    monkeypatch, error, code, expected
):
    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")

    async def capture(*_arguments):
        return "", error, code

    monkeypatch.setattr(runner, "_capture", capture)
    assert (await runner.image_present("sha256:dd"))[0] is expected


async def test_stale_podman_pause_process_is_explained(monkeypatch):
    """After a Core container restart, Podman's own error names no recovery."""

    runner = ContainerSandboxRunner(runtime="/usr/bin/podman")

    async def spawn(*_argv, **_options):
        output, error = asyncio.StreamReader(), asyncio.StreamReader()
        output.feed_eof()
        error.feed_data(b"cannot set user namespace\n")
        error.feed_eof()

        async def wait():
            return 1

        return SimpleNamespace(stdout=output, stderr=error, returncode=1, wait=wait)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    present, detail = await runner.image_present("sha256:dd")
    assert present is None
    assert "pause.pid" in detail and "tmpfs" in detail


@pytest.mark.skipif(sys.platform != "linux", reason="reads Linux process parents")
@pytest.mark.anyio
async def test_stopped_image_build_ends_its_detached_step(tmp_path):
    from nebula.v3.sandbox import _communicate_limited

    pid_file = tmp_path / "step"
    process = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        f"setsid sh -c 'echo $$ > {pid_file}; exec sleep 300' & wait",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    with pytest.raises(asyncio.TimeoutError):
        await _communicate_limited(
            process, timeout_seconds=1, output_bytes=10, end_children=True
        )
    step = int(pid_file.read_text())
    for _ in range(50):
        status = Path(f"/proc/{step}/stat")
        if (
            not status.exists()
            or status.read_text().rsplit(")", 1)[1].split()[0] == "Z"
        ):
            return
        await asyncio.sleep(0.05)
    pytest.fail("the build step outlived its client")


async def test_orphan_cleanup_leaves_terminals_the_caller_does_not_own(
    tmp_path, monkeypatch
):
    runtime = tmp_path / "podman"
    runtime.write_text("test runtime", encoding="utf-8")
    runtime.chmod(0o755)
    monkeypatch.setattr(ContainerSandboxRunner, "_trusted_runtime_paths", (runtime,))
    runner = ContainerSandboxRunner(runtime=str(runtime))
    removed: list[str] = []

    async def capture(*arguments):
        if arguments == ("--version",):
            return "podman version 4.9.3", "", 0
        return "nebula-terminal-mine-1\nnebula-terminal-other-1\n", "", 0

    async def remove(name):
        removed.append(name)

    monkeypatch.setattr(runner, "_capture", capture)
    monkeypatch.setattr(runner, "_force_remove", remove)
    await runner.cleanup_terminal_containers(lambda name: "-mine-" in name)

    assert removed == ["nebula-terminal-mine-1"]
