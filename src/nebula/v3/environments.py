"""Operator-enabled SSH environments: settings, discovery view, and agent tools.

``ssh_environments`` reads ``~/.ssh/config`` and talks to the system client.
This module joins that view with the operator's saved choices
(:class:`SshEnvironment`) and turns enabled hosts into ordinary broker tools,
one ``ssh.<host>.run_command`` per host, so remote commands share the ledger,
approval, and artifact path used by every other tool.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import signal
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from pydantic import Field

from . import ssh_environments as ssh
from .command_guard import command_guard_refusal
from .diagnostics import record_caught_exception
from .domain import (
    NebulaModel,
    RiskClass,
    SshEnvironment,
    SshEnvironmentApproval,
    SshEnvironmentProbe,
    ToolCallOrigin,
    utc_now,
)
from .ssh_memory_client import SshMemoryRunner
from .storage import ConflictError, NebulaStore, NotFoundError

MAX_STREAM_BYTES = 1_000_000
DEFAULT_COMMAND_TIMEOUT_SECONDS = 300
MAX_COMMAND_TIMEOUT_SECONDS = 3_600
# Memory jobs of SSH commands; each runs in its own group on its host.
SSH_COMMAND_KIND = "ssh_command"
# How often a group left populated by a finished command is checked again.
DETACHED_CHECK_SECONDS = 30.0
_settling: set[asyncio.Task[None]] = set()


class SshEnvironmentResolved(NebulaModel):
    hostname: str
    user: str
    port: int
    identity_files: list[str] = Field(default_factory=list)
    options: dict[str, str] = Field(default_factory=dict)


class SshEnvironmentHost(NebulaModel):
    alias: str
    aliases: list[str] = Field(default_factory=list)
    comment: str = ""
    source: str | None = None
    line: int | None = None
    in_config: bool = True
    resolved: SshEnvironmentResolved | None = None
    resolve_error: str | None = None
    environment: SshEnvironment | None = None


class SshEnvironmentDiscovery(NebulaModel):
    config_path: str
    config_exists: bool
    ssh_available: bool
    files_read: list[str] = Field(default_factory=list)
    skipped_patterns: list[str] = Field(default_factory=list)
    skipped_match_blocks: int = 0
    errors: list[str] = Field(default_factory=list)
    hosts: list[SshEnvironmentHost] = Field(default_factory=list)
    read_at: Any = Field(default_factory=utc_now)


class SshEnvironmentSettings(NebulaModel):
    """Operator-editable fields; omitted fields keep their saved value."""

    display_name: str | None = Field(default=None, max_length=200)
    enabled: bool | None = None
    notes: str | None = Field(default=None, max_length=4_000)
    working_directory: str | None = Field(default=None, max_length=1_024)
    command_approval: SshEnvironmentApproval | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    expected_absent: bool = False


def environment_id(alias: str) -> str:
    return f"ssh:{alias}"


class SshEnvironmentService:
    def __init__(
        self,
        store: NebulaStore,
        *,
        config_path: Path | str | None = None,
        probe: Callable[[str], ssh.SshProbeResult] | None = None,
    ) -> None:
        self.store = store
        self.config_path = config_path
        self._probe = probe or (lambda alias: ssh.probe_host(alias, self.config_path))

    async def get(self, alias: str) -> SshEnvironment | None:
        try:
            return await self.store.get(SshEnvironment, environment_id(alias))
        except NotFoundError:  # diagnostic-expected: a host without saved settings
            return None

    async def saved(self) -> list[SshEnvironment]:
        return await self.store.list_entities(SshEnvironment, limit=1_000)

    async def discover(self, *, resolve: bool = True) -> SshEnvironmentDiscovery:
        """List config hosts with saved settings; ``resolve`` adds ``ssh -G`` facts."""

        scan = await asyncio.to_thread(ssh.discover_hosts, self.config_path)
        available = ssh.ssh_binary() is not None
        facts: dict[str, SshEnvironmentResolved] = {}
        failures: dict[str, str] = {}
        for entry in scan.hosts if available and resolve else ():
            try:
                # Runs ``ssh -G``, which can take seconds a host.
                host = await asyncio.to_thread(
                    ssh.resolve_host, entry.alias, self.config_path
                )
                facts[entry.alias] = SshEnvironmentResolved(
                    hostname=host.hostname,
                    user=host.user,
                    port=host.port,
                    identity_files=list(host.identity_files),
                    options=host.options,
                )
            except Exception as exc:  # diagnostic-expected: shown on the host row
                failures[entry.alias] = str(exc)[:500] or type(exc).__name__
        # Read last: a setting saved while the hosts resolved must show.
        saved = {item.alias: item for item in (await self.saved())}
        hosts: list[SshEnvironmentHost] = []
        for entry in scan.hosts:
            hosts.append(
                SshEnvironmentHost(
                    alias=entry.alias,
                    aliases=list(entry.aliases),
                    comment=entry.comment,
                    source=entry.source,
                    line=entry.line,
                    resolved=facts.get(entry.alias),
                    resolve_error=failures.get(entry.alias),
                    environment=saved.pop(entry.alias, None),
                )
            )
        # Settings for hosts that disappeared from the config stay visible so
        # the operator can see why a host stopped working and forget it.
        for alias, environment in sorted(saved.items()):
            hosts.append(
                SshEnvironmentHost(
                    alias=alias, in_config=False, environment=environment
                )
            )
        return SshEnvironmentDiscovery(
            config_path=scan.path,
            config_exists=scan.exists,
            ssh_available=available,
            files_read=scan.files_read,
            skipped_patterns=scan.skipped_patterns,
            skipped_match_blocks=scan.skipped_match_blocks,
            errors=scan.errors,
            hosts=hosts,
        )

    def _require_configured(self, alias: str) -> None:
        if alias not in {
            host.alias for host in ssh.discover_hosts(self.config_path).hosts
        }:
            raise NotFoundError(f"Host {alias!r} is not defined in the SSH config")

    async def save(
        self, alias: str, settings: SshEnvironmentSettings
    ) -> SshEnvironment:
        changes = settings.model_dump(
            exclude_unset=True, exclude={"expected_revision", "expected_absent"}
        )
        if "working_directory" in changes:
            changes["working_directory"] = (
                changes["working_directory"] or ""
            ).strip() or None
        existing = await self.get(alias)
        if (settings.expected_absent and existing is not None) or (
            settings.expected_revision is not None and existing is None
        ):
            raise ConflictError("SSH settings changed; read the host again")
        if existing is None:
            self._require_configured(alias)
            return await self.store.create(
                SshEnvironment(id=environment_id(alias), alias=alias, **changes)
            )
        return await self.store.update(
            SshEnvironment,
            existing.id,
            changes,
            expected_revision=settings.expected_revision,
        )

    async def forget(self, alias: str, *, expected_revision: int | None = None) -> None:
        existing = await self.get(alias)
        if existing is None:
            raise NotFoundError(f"No saved settings for SSH host {alias!r}")
        (
            await self.store.delete(
                SshEnvironment, existing.id, expected_revision=expected_revision
            )
        )

    async def install_memory_runner(self, alias: str) -> SshEnvironment:
        """Install the protected memory runner on the host, then test it again.

        The result is in the returned host's ``last_probe``; a failed install
        keeps the probe's status and explains why in ``memory_runner_detail``.
        """

        from .ssh_memory_client import install_runner

        existing = await self.get(alias)
        if existing is None:
            self._require_configured(alias)
        installed, detail = await install_runner(alias, config_path=self.config_path)
        environment = await self.probe(alias)
        probe = environment.last_probe
        if installed and probe is not None and probe.memory_runner == "ready":
            return environment
        if probe is None:
            return environment
        return await self.store.update(
            SshEnvironment,
            environment.id,
            {
                "last_probe": probe.model_copy(
                    update={
                        "memory_runner_detail": (
                            detail
                            if not installed
                            else probe.memory_runner_detail or detail
                        )[:500]
                    }
                )
            },
        )

    async def probe(self, alias: str) -> SshEnvironment:
        existing = await self.get(alias)
        if existing is None:
            self._require_configured(alias)
        result = await asyncio.to_thread(self._probe, alias)
        snapshot = SshEnvironmentProbe(
            status=result.status,
            latency_ms=result.latency_ms,
            system=result.system[:100],
            os_version=result.os_version[:200],
            arch=result.arch[:50],
            model=result.model[:200],
            tools=list(result.tools)[:64],
            passwordless_sudo=result.passwordless_sudo,
            detail=result.detail[:1_000],
            memory_runner=result.memory_runner,
            memory_runner_detail=result.memory_runner_detail[:500],
            memory_capacity_bytes=result.memory_capacity_bytes,
            memory_enforcement=result.memory_enforcement,
        )
        if existing is None:
            return await self.store.create(
                SshEnvironment(
                    id=environment_id(alias), alias=alias, last_probe=snapshot
                )
            )
        return await self.store.update(
            SshEnvironment,
            existing.id,
            {"last_probe": snapshot},
        )


async def resolve_ssh_environments(
    store: NebulaStore,
    ids: list[str] | None,
    *,
    config_path: Path | str | None = None,
) -> tuple[SshEnvironment, ...]:
    """Enabled hosts for a turn, enriched with optional SSH-config metadata."""

    if ids is None:
        selected = tuple(
            sorted(
                (
                    item
                    for item in (await store.list_entities(SshEnvironment, limit=1_000))
                    if item.enabled
                ),
                key=lambda item: item.alias,
            )
        )
    else:
        explicit: list[SshEnvironment] = []
        for item_id in dict.fromkeys(ids):
            environment = await store.get(SshEnvironment, item_id)
            if not environment.enabled:
                raise ValueError(
                    f"SSH environment {environment.label!r} is not enabled"
                )
            explicit.append(environment)
        selected = tuple(explicit)

    # Comments immediately below a concrete ``Host`` line are portable,
    # behavior-free metadata. Read them at turn preparation so edits to
    # ~/.ssh/config reach the model without silently rewriting Core settings.
    comments = {
        host.alias: host.comment.strip()
        for host in (await asyncio.to_thread(ssh.discover_hosts, config_path)).hosts
        if host.comment.strip()
    }
    enriched: list[SshEnvironment] = []
    for environment in selected:
        config_metadata = comments.get(environment.alias, "")[:4_000]
        saved_notes = environment.notes.strip()
        if config_metadata:
            guidance = f"SSH config metadata: {config_metadata}"
            if saved_notes and saved_notes != config_metadata:
                guidance += f"\nNebula notes: {saved_notes}"
            enriched.append(environment.model_copy(update={"notes": guidance}))
        else:
            enriched.append(environment)
    return tuple(enriched)


async def enabled_snapshot_ssh_ids(store: NebulaStore, hosts: Any) -> list[str]:
    """Ids of a turn's recorded SSH hosts that are still saved and enabled.

    A turn Core starts on its own repeats the hosts an earlier turn was given.
    A host the operator removed or disabled since is dropped rather than
    failing that turn, and nothing outside the recorded hosts is added.
    """

    return await enabled_ssh_ids(
        store,
        [
            host.get("id") if isinstance(host, dict) else None
            for host in (hosts if isinstance(hosts, list) else [])
        ],
    )


async def enabled_ssh_ids(store: NebulaStore, host_ids: Iterable[Any]) -> list[str]:
    """The given host ids that are still saved and enabled, in order."""

    ids: list[str] = []
    for host_id in host_ids:
        if not isinstance(host_id, str):
            continue
        try:
            environment = await store.get(SshEnvironment, host_id)
        except NotFoundError:  # diagnostic-expected: the host was removed since it was chosen; the turn runs without it
            continue
        if environment.enabled:
            ids.append(host_id)
    return ids


def ssh_tool_name(alias: str) -> str:
    stem = re.sub(r"[^a-z0-9_-]+", "-", alias.casefold()).strip("-_")[:60] or "host"
    if stem != alias:
        # Distinct aliases that normalize alike must still get distinct tools.
        stem = f"{stem}-{hashlib.sha256(alias.encode()).hexdigest()[:6]}"
    return f"ssh.{stem}.run_command"


def _describe(environment: SshEnvironment, *, core_host: bool = False) -> str:
    facts: list[str] = []
    probe = environment.last_probe
    if probe is not None and probe.status == "reachable":
        facts.append(
            " ".join(
                part for part in (probe.os_version or probe.system, probe.arch) if part
            )
        )
        if probe.model:
            facts.append(probe.model)
        if probe.tools:
            facts.append("has " + ", ".join(probe.tools))
        if probe.passwordless_sudo is False:
            facts.append("sudo needs a password, so do not use sudo")
    lines = [
        # The UI reads the host from this exact first line on approval cards.
        f"Run a shell command on the operator's machine {' '.join(environment.label.split())} "
        f"(SSH host {environment.alias}).",
        "The command runs in /bin/sh on that machine, not in the Nebula workspace; "
        "files there are separate from the workspace.",
    ]
    if core_host:
        lines.append(
            "This SSH host is the same machine as the Nebula host, where Nebula "
            "Core runs. A run_command that runs directly on the Nebula host runs "
            "here too, so an error from this tool means the SSH route failed, not "
            "that the machine is down."
        )
    if facts:
        lines.append("Host: " + "; ".join(facts) + ".")
    if environment.working_directory:
        lines.append(f"Default directory: {environment.working_directory}.")
    if environment.notes.strip():
        lines.append("Host guidance: " + environment.notes.strip())
    lines.append(
        "Commands are non-interactive (no stdin, no password prompts). Returns exit "
        "code, stdout and stderr."
    )
    return "\n".join(lines)


STOP_GRACE_SECONDS = 5


async def _stop_process_group(process: asyncio.subprocess.Process) -> None:
    """Stop ssh and, through it, the remote command; escalate if it lingers."""

    for signum in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:  # diagnostic-expected: the command already exited
            break
        try:
            await asyncio.wait_for(process.wait(), timeout=STOP_GRACE_SECONDS)
        except asyncio.TimeoutError:  # diagnostic-expected: escalates to SIGKILL
            continue
        break
    await process.wait()


async def run_remote_command(
    alias: str,
    command: str,
    *,
    cwd: str | None,
    timeout_seconds: int,
    config_path: Path | str | None = None,
) -> tuple[int | None, bytes, bytes, bool]:
    """Run one command over ssh. Returns ``(exit_code, stdout, stderr, timed_out)``."""

    argv = ssh.remote_command_argv(alias, command, cwd=cwd, path=config_path)
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    async def drain(stream: asyncio.StreamReader | None) -> bytes:
        if stream is None:
            return b""
        chunks: list[bytes] = []
        size = 0
        while chunk := await stream.read(65_536):
            if size < MAX_STREAM_BYTES:
                chunks.append(chunk[: MAX_STREAM_BYTES - size])
            size += len(chunk)
        return b"".join(chunks)

    readers = asyncio.gather(drain(process.stdout), drain(process.stderr))
    timed_out = False
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout_seconds)
    except asyncio.TimeoutError:  # diagnostic-expected: timed-out result
        timed_out = True
        await _stop_process_group(process)
    except (
        asyncio.CancelledError
    ):  # diagnostic-expected: a stopped turn stops its remote command
        # The stop signal goes out before the cancellation propagates, so
        # pressing Stop on a turn ends the remote command instead of leaving
        # it running until its timeout. The output is discarded, so the
        # readers are released rather than drained.
        await _stop_process_group(process)
        readers.cancel()
        raise
    stdout, stderr = await readers
    return (None if timed_out else process.returncode), stdout, stderr, timed_out


async def run_managed_remote_command(
    memory_compute: Any,
    runner: SshMemoryRunner,
    script: str,
    *,
    project_id: str | None,
    resource_id: str,
    timeout_seconds: int,
) -> tuple[int | None, bytes, bytes, bool, str, str]:
    """Run one command inside its own memory group on the SSH host.

    Returns ``(exit_code, stdout, stderr, timed_out, job_id, note)``. A command
    that timed out, was stopped, or failed has its group removed at once, which
    ends every process it started. After a normal exit, processes it left
    running keep the group, and its reservation, until they exit.
    """

    from uuid import uuid4

    job_id = f"ssh-{uuid4().hex}"
    job = await memory_compute.open_host_job(
        runner,
        job_id=job_id,
        project_id=project_id,
        resource_kind=SSH_COMMAND_KIND,
        resource_id=resource_id,
        labels={"ssh_alias": runner.alias},
    )
    reason = "failed"
    try:
        exit_code, stdout, stderr, timed_out = await runner.run(
            job_id, script, timeout_seconds=timeout_seconds
        )
        reason = "cancelled" if timed_out else "completed"
    except asyncio.CancelledError:  # diagnostic-expected: a stopped turn
        reason = "cancelled"
        raise
    finally:
        if reason != "completed":
            await asyncio.shield(job.close(reason))
    report, unread = None, True
    try:
        report = await runner.observe(job_id)
        unread = False
    except Exception as error:
        # The command finished; only its group could not be read (the host
        # rebooted or the connection dropped). Keep its result and let the
        # settle task release the group once the host answers.
        record_caught_exception(
            "runtime",
            "runtime.ssh.command_unobserved",
            "An SSH command's group could not be read; its memory stays held.",
            error,
            stage="ssh-command-settle",
        )
    finally:
        # Also on cancellation: no exit may leave the job without an owner
        # that will settle it.
        if unread or (report is not None and report.get("populated")):
            task = asyncio.create_task(_settle_detached(runner, job))
            _settling.add(task)
            task.add_done_callback(_settling.discard)
    if not unread and not (report is not None and report.get("populated")):
        await job.close("completed")
    note = ""
    if job.outcome == "memory_limit_exceeded" or (
        report is not None and report.get("oom_kill_count")
    ):
        limit = (report or {}).get("max_bytes")
        size = f" of {limit // (1 << 20)} MiB" if type(limit) is int else ""
        killer = (
            "Nebula's memory watchdog killed the command's processes"
            if (report or {}).get("enforcement") == "watchdog"
            else "The kernel killed a process"
        )
        note = (
            f"{killer} for exceeding this command's memory limit{size} "
            f"on {runner.alias}."
        )
    return exit_code, stdout, stderr, timed_out, job_id, note


async def _settle_detached(runner: SshMemoryRunner, job: Any) -> None:
    """Release a finished command's group once what it left running exits."""

    try:
        while not job.ended:
            await asyncio.sleep(DETACHED_CHECK_SECONDS)
            try:
                report = await runner.observe(job.job_id)
            except Exception as error:
                # An unreadable group keeps its charge: releasing it could
                # leave an unseen process running without a reservation.
                record_caught_exception(
                    "runtime",
                    "runtime.ssh.command_unobserved",
                    "An SSH command's group could not be read; its memory stays held.",
                    error,
                    stage="ssh-command-settle",
                )
                continue
            if not (report and report.get("populated")):
                break
        if not job.ended:
            await job.close("completed")
    except Exception as error:
        record_caught_exception(
            "runtime",
            "runtime.ssh.command_settle_failed",
            "An SSH command's memory could not be released yet; cleanup recovery keeps it charged.",
            error,
            stage="ssh-command-settle",
        )


def build_ssh_tool_plugins(
    environments: tuple[SshEnvironment, ...],
    *,
    config_path: Path | str | None = None,
    memory_compute=None,
) -> list[Any]:
    """One broker plugin per enabled host; ``ask`` hosts require approval."""

    from .tools import ToolExecutionResult, ToolPlugin, ToolSpec

    class SshCommandPlugin(ToolPlugin):
        def __init__(self, environment: SshEnvironment) -> None:
            self.environment = environment
            self.spec = ToolSpec(
                name=ssh_tool_name(environment.alias),
                description=_describe(
                    environment,
                    core_host=ssh.is_core_host(environment.alias, config_path),
                )[:10_000],
                input_schema={
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200_000,
                            "description": "POSIX shell command to run on the host.",
                        },
                        "cwd": {
                            "type": "string",
                            "maxLength": 1_024,
                            "description": "Remote directory; defaults to the host's configured directory or home.",
                        },
                        "timeout_seconds": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_COMMAND_TIMEOUT_SECONDS,
                            "default": DEFAULT_COMMAND_TIMEOUT_SECONDS,
                        },
                    },
                    "required": ["command"],
                    "additionalProperties": False,
                },
                output_schema={"type": "object", "additionalProperties": True},
                risk_class=RiskClass.WORKSPACE_WRITE,
                timeout_seconds=MAX_COMMAND_TIMEOUT_SECONDS + 60,
                requires_approval=environment.command_approval
                != SshEnvironmentApproval.ALLOW,
            )

        async def execute(self, invocation: Any, runner: Any) -> Any:
            del runner
            from .temporary_command_override import unmanaged_commands_allowed

            bypass = getattr(
                invocation, "origin", None
            ) == ToolCallOrigin.CHAT and unmanaged_commands_allowed(
                invocation.engagement_id
            )
            # A host with the protected memory runner always uses it. Without
            # one, only the operator's temporary exception runs raw SSH.
            managed = None
            if memory_compute is not None:
                candidate = SshMemoryRunner(
                    self.environment.alias, config_path=config_path
                )
                capability = await candidate.capabilities()
                if capability.enforced:
                    managed = candidate
                elif not bypass:
                    await memory_compute.reject_unsupported(
                        "ssh",
                        project_id=invocation.engagement_id,
                        resource_kind=SSH_COMMAND_KIND,
                        resource_id=invocation.id,
                        detail=capability.detail,
                    )
            elif not bypass:
                raise ValueError(
                    "SSH compute requires a memory-runner/v1 agent; no unrestricted SSH fallback is permitted"
                )
            arguments = invocation.arguments
            cwd = arguments.get("cwd") or self.environment.working_directory
            timeout = int(
                arguments.get("timeout_seconds") or DEFAULT_COMMAND_TIMEOUT_SECONDS
            )
            refusal = await command_guard_refusal(str(arguments["command"]), cwd)
            if refusal:
                return ToolExecutionResult(
                    output={"refused": "command_guard"},
                    stdout="",
                    stderr=refusal,
                    exit_code=2,
                    execution={
                        "runtime": "ssh",
                        "ssh_environment_id": self.environment.id,
                        "ssh_alias": self.environment.alias,
                        "cwd": cwd,
                        "refused": True,
                    },
                )
            started = utc_now()
            failure = ""
            exit_code: int | None = None
            stdout = stderr = b""
            timed_out = False
            memory_job_id: str | None = None
            try:
                if managed is not None:
                    (
                        exit_code,
                        stdout,
                        stderr,
                        timed_out,
                        memory_job_id,
                        failure,
                    ) = await run_managed_remote_command(
                        memory_compute,
                        managed,
                        ssh.remote_script(str(arguments["command"]), cwd),
                        project_id=invocation.engagement_id,
                        resource_id=invocation.id,
                        timeout_seconds=timeout,
                    )
                else:
                    exit_code, stdout, stderr, timed_out = await run_remote_command(
                        self.environment.alias,
                        str(arguments["command"]),
                        cwd=cwd,
                        timeout_seconds=timeout,
                        config_path=config_path,
                    )
            except Exception as exc:
                record_caught_exception(
                    "runtime",
                    "runtime.ssh.command_start_failed",
                    "An SSH command could not start.",
                    exc,
                    stage="execute",
                    metadata={"transport": "ssh", "operation": "run_command"},
                )
                failure = str(exc) or type(exc).__name__
            completed = utc_now()
            error_text = stderr.decode("utf-8", errors="replace")
            if exit_code == 255 and not failure:
                failure = (
                    f"SSH connection failed ({ssh.classify_ssh_failure(error_text)})."
                )
            if timed_out:
                failure = f"Command timed out after {timeout} seconds and was stopped."
            if failure:
                error_text = f"{error_text.rstrip()}\n{failure}".strip()
            return ToolExecutionResult(
                output={},
                stdout=stdout.decode("utf-8", errors="replace"),
                stderr=error_text,
                exit_code=exit_code if exit_code is not None else 1,
                stdout_truncated=len(stdout) >= MAX_STREAM_BYTES,
                stderr_truncated=len(stderr) >= MAX_STREAM_BYTES,
                execution={
                    "runtime": "ssh",
                    "ssh_environment_id": self.environment.id,
                    "ssh_alias": self.environment.alias,
                    "ssh_environment_name": self.environment.label,
                    "cwd": cwd,
                    "started_at": started.isoformat(),
                    "completed_at": completed.isoformat(),
                    "duration_seconds": max(0.0, (completed - started).total_seconds()),
                    "timed_out": timed_out,
                    "memory_managed": managed is not None,
                    "memory_job_id": memory_job_id,
                },
            )

    return [SshCommandPlugin(environment) for environment in environments]
