"""Session-scoped Bash automation in a digest-pinned OCI environment.

The model-visible contract is intentionally fixed: ``run_command`` starts a
Bash process and ``process_io`` observes or controls it. Executables inside the
runtime are ordinary PATH entries; they are never represented as installable
Nebula tools.
"""

from __future__ import annotations

from .work_priority import is_high
from .workspace_provenance import WorkspaceProvenanceService
from .async_utils import finish_cleanup, MaybeAsync

from .async_utils import call_async, resolve_workspace

import asyncio
import hashlib
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select

from .capture_ownership import abandoned_capture, create_capture_directory
from .database import EntityRow
from .runtime_coordination import LeaseLost
from .command_guard import command_guard_refusal
from .artifacts import ArtifactStore
from .diagnostics import (
    create_diagnostic_task,
    record_caught_exception,
    record_diagnostic,
)
from .memory_budget import HOST_COMMAND_KIND, host_command_labels
from .memory_policy import MemoryAdmissionTimeout
from .memory_runtime import HostCommandCancelled
from .process_results import (
    INVALID_RESULTS_KEY,
    MAX_PROCESS_RESULTS_BODY_BYTES as MAX_PROCESS_RESULTS_BODY_BYTES,
    MAX_RESULTS_OUTPUT_BYTES as MAX_RESULTS_OUTPUT_BYTES,
    ProcessResultsAccepted as ProcessResultsAccepted,
    ProcessResultsRequest,
    command_execution_id,
    results_key_digest,
    results_key_matches,
)
from .process_reaping import (
    kill_marked,
    marked_identities,
    marked_processes,
    marker_supported,
    new_owner_token,
    orphaned_marked,
    owner_environment,
)
from .domain import (
    Approval,
    ApprovalStatus,
    Artifact,
    AutomationApprovalPolicy,
    AutomationNetworkMode,
    AutomationProjectPolicy,
    AutomationSession,
    AutomationSessionStatus,
    ChatTurn,
    ChatTurnStatus,
    CommandExecution,
    CommandExecutionStatus,
    Engagement,
    RiskClass,
    RunnerProfile as StoredRunnerProfile,
    ScopePolicy,
    VpnProfile,
    ToolCall,
    ToolCallOrigin,
    WorkspaceChange,
    utc_now,
)
from .credential_placeholders import (
    environment_name,
    held_secret_bytes,
    scrub_bytes,
    substitute,
    to_environment_references,
)
from .redaction import SECRET_TAIL_BYTES, held_token_bytes, redact_text
from .runtime_prepared_catalog import KALI_IMAGE_MISSING_DETAIL
from .saved_credentials import saved_credentials_in
from .sandbox import (
    ContainerEgressController,
    ContainerSandboxRunner,
    EgressLease,
    EgressRule,
    SandboxContainerUser,
    SandboxExecutionKind,
    SandboxLimits,
    SandboxNetwork,
    SandboxRequest,
    SandboxRootFilesystem,
    SandboxUnavailable,
    SandboxWorkspaceAccess,
    _runtime_environment,
)
from .storage import (
    REVISE_ATTEMPTS,
    ConflictError,
    CorruptRecordError,
    NebulaStore,
    NotFoundError,
    RevisionConflict,
    StoreTransaction,
)
from .credentials import CredentialStore
from .tools import GuidedToolError


MAX_COMMAND_CHARACTERS = 200_000
MAX_PROCESS_INPUT_BYTES = 1_048_576
MAX_POLL_BYTES = 32_768
MAX_CAPTURE_BYTES = 100 * 1024 * 1024
# How long stream capture may lag a finished process before it is abandoned
# (a detached descendant can hold the pipes open indefinitely).
DRAIN_SETTLE_SECONDS = 5.0
HOST_EXIT_POLL_SECONDS = 0.25
HOST_PIPE_RELEASE_SECONDS = 2.0
# How often a finished managed Host command checks that capture reached EOF.
# The pipes normally close with the command, so the first few checks pass; a
# 0.25 s tick here added up to a quarter second to every command's result.
HOST_PIPE_EOF_POLL_SECONDS = 0.005
# Marker kind for Host command process trees (process_reaping.OWNER_ENV).
HOST_COMMAND_MARKER = "host-command"
# Open observations of an ended Core whose commands are read together, and those
# closed in one transaction.
OBSERVATION_READ_CHUNK = 5000
OBSERVATION_CLOSE_BATCH = 25
ORPHAN_TORN_DOWN = "Core restarted; detached runtime teardown requested"
# Leftover Host processes (docs/design/host-command-queue.md, "Leftover
# processes"): a process is leftover when the shell of the command that started
# it has exited -- so ``process_io`` reports that command terminal and nothing
# in Nebula can address the process -- and the chat turn that ran the command
# has ended (complete, failed, cancelled, interrupted or deleted). Core then
# kills it and records the count. A background command whose own shell still
# runs is addressable and is never leftover; it keeps its timeout. Commands
# without a chat turn (missions, the API) keep their leftovers until their
# automation session closes.
_TURN_ENDED = frozenset(
    {
        ChatTurnStatus.COMPLETE,
        ChatTurnStatus.FAILED,
        ChatTurnStatus.CANCELLED,
        ChatTurnStatus.INTERRUPTED,
    }
)


@dataclass(frozen=True)
class LeftoverOwner:
    """The chat turn whose end makes a command's leftover processes reapable."""

    turn_id: str
    ended: Callable[[], Awaitable[bool]]
    reaped: Callable[[int | None], Awaitable[None]]


_IMAGE_PATTERN = re.compile(
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?"
    r"(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+@sha256:[0-9a-f]{64}"
)


class AutomationRuntimeError(RuntimeError):
    """Base class for safe automation runtime failures."""


class AutomationRuntimeUnavailable(AutomationRuntimeError):
    """The pinned local runtime cannot currently be used."""


class CommandFolderUnavailable(AutomationRuntimeUnavailable, GuidedToolError):
    """The command's folder cannot be entered, so the command did not run."""

    def __init__(self, folder: str) -> None:
        detail = f"The command was not run: cannot enter {folder}"
        GuidedToolError.__init__(
            self,
            detail,
            code="command_folder_unavailable",
            category="unavailable_resource",
            problem=redact_text(detail)[:500],
            next_action="Check the folder, then run the command with a cwd that "
            "exists and that Nebula's account may enter.",
            field="cwd",
            before_execution=True,
        )


class AutomationPolicyDenied(AutomationRuntimeError):
    """A hard project or sandbox boundary denied the request."""


class CommandApprovalRequired(AutomationRuntimeError):
    def __init__(self, approval: Approval) -> None:
        super().__init__("command execution requires operator approval")
        self.approval = approval


class RunCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1, max_length=MAX_COMMAND_CHARACTERS)
    # Empty means the workspace, as models often send "" for an unused optional.
    cwd: str = Field(default=".", max_length=4_096)
    timeout_ms: int | None = Field(default=None, ge=1_000, le=86_400_000)
    background: bool = False
    network: AutomationNetworkMode = AutomationNetworkMode.NONE

    @field_validator("command")
    @classmethod
    def command_has_no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("command cannot contain NUL bytes")
        return value

    @field_validator("cwd")
    @classmethod
    def cwd_has_no_nul(cls, value: str) -> str:
        path = Path(value)
        if "\x00" in value:
            raise ValueError("cwd cannot contain NUL bytes")
        return path.as_posix() or "."


class ProcessIORequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["poll", "write", "terminate"] = "poll"
    input: str | None = Field(default=None, max_length=MAX_PROCESS_INPUT_BYTES)
    max_bytes: int = Field(default=MAX_POLL_BYTES, ge=1, le=MAX_POLL_BYTES)

    @model_validator(mode="after")
    def input_matches_action(self) -> "ProcessIORequest":
        if self.action == "write" and self.input is None:
            raise ValueError("write requires input")
        if self.action != "write" and self.input is not None:
            raise ValueError("input is only accepted by write")
        return self


class CommandResult(BaseModel):
    schema_: Literal["nebula.command-result/v1"] = Field(
        default="nebula.command-result/v1", alias="schema"
    )
    session_id: str
    process_id: str
    execution_id: str
    status: CommandExecutionStatus
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    output_truncated: bool = False
    stdout_artifact_id: str | None = None
    stderr_artifact_id: str | None = None
    redacted_stdout_artifact_id: str | None = None
    redacted_stderr_artifact_id: str | None = None
    workspace_changes: list[WorkspaceChange] = Field(default_factory=list)
    network_granted: bool = False
    untrusted_data: bool = True
    results_url: str | None = None
    results_api_key: str | None = None
    chat_session_id: str | None = None
    chat_turn_id: str | None = None
    tool_call_id: str | None = None


class AutomationRuntimeInfo(BaseModel):
    configured: bool
    ready: bool
    image: str | None = None
    digest: str | None = None
    runner_profile_id: str | None = None
    detail: str
    inventory: list[dict[str, str]] = Field(default_factory=list)


class RuntimeBackendProcess(ABC):
    stdout: asyncio.StreamReader
    stderr: asyncio.StreamReader

    @abstractmethod
    async def write(self, data: bytes) -> None:
        raise NotImplementedError

    @abstractmethod
    async def wait(self) -> int:
        raise NotImplementedError

    @abstractmethod
    async def terminate(self) -> None:
        raise NotImplementedError


class RuntimeBackendSession(ABC):
    @property
    @abstractmethod
    def network_enabled(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def enable_network(self) -> None:
        raise NotImplementedError

    @abstractmethod
    async def run(
        self,
        process_id: str,
        command: str,
        cwd: str,
        extra_env: dict[str, str] | None = None,
    ) -> RuntimeBackendProcess:
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> None:
        raise NotImplementedError


@dataclass(frozen=True)
class SessionLaunch:
    session_id: str
    runner: ContainerSandboxRunner
    image: str
    workspace: Path
    limits: SandboxLimits
    project_id: str | None = None
    egress_rules: tuple[EgressRule, ...] = ()
    egress_domains: tuple[str, ...] = ()
    egress_ports: tuple[int, ...] = ()
    resolv_conf: Path | None = None
    network_granted: bool = False
    workspace_access: SandboxWorkspaceAccess = SandboxWorkspaceAccess.WRITE
    container_user: SandboxContainerUser = SandboxContainerUser.NON_ROOT
    loopback_only: bool = False
    vpn_config: str | None = None
    notebook_data_directory: Path | None = None


class _ContainerProcess(RuntimeBackendProcess):
    def __init__(
        self,
        *,
        process: asyncio.subprocess.Process,
        session: "ContainerRuntimeSession",
        process_id: str,
        pid_file: str,
    ) -> None:
        if process.stdout is None or process.stderr is None:
            raise AutomationRuntimeUnavailable(
                "container process streams are unavailable"
            )
        self.process = process
        self.stdout = process.stdout
        self.stderr = process.stderr
        self.session = session
        self.process_id = process_id
        self.pid_file = pid_file

    async def write(self, data: bytes) -> None:
        if self.process.stdin is None or self.process.returncode is not None:
            raise AutomationRuntimeError("process stdin is closed")
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def wait(self) -> int:
        return int(await self.process.wait())

    async def terminate(self) -> None:
        await self.session._signal_process(self.pid_file, "TERM")
        try:
            await asyncio.wait_for(self.process.wait(), timeout=2)
        except asyncio.TimeoutError:
            # diagnostic-expected: TERM escalation to KILL is bounded cleanup control flow.
            await self.session._signal_process(self.pid_file, "KILL")
            try:
                await asyncio.wait_for(self.process.wait(), timeout=2)
            except asyncio.TimeoutError:
                # diagnostic-expected: the final local kill is the verified fallback.
                if self.process.returncode is None:
                    self.process.kill()
                    await self.process.wait()


class HostRuntimeProcess(RuntimeBackendProcess):
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        assert process.stdout is not None and process.stderr is not None
        self.stdout = process.stdout
        self.stderr = process.stderr
        self._exit_waiter: asyncio.Task[int] | None = None

    async def write(self, data: bytes) -> None:
        if self.process.stdin is None or self.process.returncode is not None:
            raise AutomationRuntimeError("process stdin is closed")
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    def _signal(self, value: int) -> None:
        try:
            os.killpg(self.process.pid, value)
        except ProcessLookupError:
            # diagnostic-expected: the supervised process group already exited.
            pass

    def _exit_task(self) -> asyncio.Task[int]:
        if self._exit_waiter is None:
            self._exit_waiter = create_diagnostic_task(
                self.process.wait(),
                feature="runtime",
                event_code="runtime.host_process_exit",
                failure_message="Host process exit supervision stopped unexpectedly.",
            )
        return self._exit_waiter

    async def _await_exit(self) -> int:
        """Return the exit code once the child itself has exited.

        ``Process.wait()`` only resolves after every stdio pipe has closed, so a
        detached descendant (``setsid nohup daemon &``) that inherited stdout or
        stderr keeps it pending long after bash exited. Watch the exit status
        as well so a foreground command, ``terminate`` and session close return.
        """

        waiter = self._exit_task()
        while self.process.returncode is None:
            await asyncio.wait({waiter}, timeout=HOST_EXIT_POLL_SECONDS)
        return int(self.process.returncode)

    async def _release_pipes(self) -> None:
        """Close stdio pipes a detached descendant kept open after exit."""

        waiter = self._exit_task()
        try:
            await asyncio.wait_for(
                asyncio.shield(waiter), timeout=HOST_PIPE_RELEASE_SECONDS
            )
            return
        except asyncio.TimeoutError:
            # diagnostic-expected: a detached descendant still holds the pipes.
            pass
        transport = getattr(self.process, "_transport", None)
        if transport is None:
            return
        transport.close()
        await asyncio.wait({waiter}, timeout=HOST_PIPE_RELEASE_SECONDS)

    async def wait(self) -> int:
        code = await self._await_exit()
        self._signal(signal.SIGKILL)
        await self._release_pipes()
        return code

    async def terminate(self) -> None:
        self._signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(self._await_exit(), timeout=2)
        except asyncio.TimeoutError:
            # diagnostic-expected: bounded escalation for a supervised host process.
            self._signal(signal.SIGKILL)
            await self._await_exit()
        self._signal(signal.SIGKILL)


class HostRuntimeSession(RuntimeBackendSession):
    """Explicitly opted-in execution as Core's OS user, without OCI isolation.

    Each command runs in its own process group, which is killed when the
    command's shell exits. Descendants that left that group (``setsid``, a
    double fork) are found by the process marker (``process_reaping``) and
    killed once they are leftover (see ``LeftoverOwner``) or the session
    closes. A process that clears its environment is not found; only the
    protected memory runner (``ManagedHostRuntimeSession``) contains those.
    """

    # How often a command that left detached processes is checked again.
    DETACHED_CHECK_SECONDS = 2.0

    def __init__(self, workspace: Path) -> None:
        if os.name != "posix" or not Path("/bin/bash").is_file():
            raise AutomationRuntimeUnavailable(
                "Host mode requires a POSIX host with /bin/bash"
            )
        self.workspace = workspace
        self._closed = False
        self.processes: list[HostRuntimeProcess] = []
        self._markers: dict[str, str] = {}
        self._leftover_watches: set[asyncio.Task[None]] = set()

    def _marked_environment(
        self, process_id: str, environment: dict[str, str]
    ) -> dict[str, str]:
        token = new_owner_token(HOST_COMMAND_MARKER, process_id)
        self._markers[process_id] = token
        return {**environment, **owner_environment(token)}

    @property
    def network_enabled(self) -> bool:
        return True

    async def enable_network(self) -> None:
        return None

    def _prepare(
        self, cwd: str, extra_env: dict[str, str] | None
    ) -> tuple[Path, dict[str, str]]:
        if self._closed:
            raise AutomationRuntimeUnavailable("host session is closed")
        directory = Path(cwd).expanduser()
        if not directory.is_absolute():
            directory = self.workspace / directory
        requested = str(directory)
        try:
            directory = directory.resolve(strict=True)
            entered = directory.is_dir() and os.access(directory, os.X_OK)
        except (OSError, RuntimeError) as error:
            # RuntimeError: a symlink loop, before Python 3.13.
            raise CommandFolderUnavailable(requested) from error
        if not entered:
            raise CommandFolderUnavailable(requested)
        environment = {
            key: value
            for key, value in os.environ.items()
            if key in {"HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR"}
        }
        environment.update(extra_env or {})
        return directory, environment

    async def run(
        self,
        process_id: str,
        command: str,
        cwd: str,
        extra_env: dict[str, str] | None = None,
    ) -> RuntimeBackendProcess:
        directory, environment = self._prepare(cwd, extra_env)
        process = await asyncio.create_subprocess_exec(
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            command,
            cwd=str(directory),
            env=self._marked_environment(process_id, environment),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        backend = HostRuntimeProcess(process)
        self.processes.append(backend)
        return backend

    def settle_after_exit(
        self, process_id: str, owner: LeftoverOwner | None = None
    ) -> None:
        """Watch a finished command's escaped descendants until they are leftover."""

        token = self._markers.get(process_id)
        if token is None or owner is None or not marker_supported():
            return
        task = create_diagnostic_task(
            self._reap_when_leftover(token, owner),
            feature="runtime",
            event_code="runtime.host_leftover_watch",
            failure_message="A Host command's leftover processes could not be stopped.",
        )
        self._leftover_watches.add(task)
        task.add_done_callback(self._leftover_watches.discard)

    async def _reap_when_leftover(self, token: str, owner: LeftoverOwner) -> None:
        while await asyncio.to_thread(marked_processes, token):
            if await _owner_ended(owner):
                count = await _kill_marked_until_gone(token)
                await owner.reaped(count)
                return
            await asyncio.sleep(self.DETACHED_CHECK_SECONDS)

    async def close(self) -> None:
        self._closed = True
        for task in list(self._leftover_watches):
            task.cancel()
        await asyncio.gather(*self._leftover_watches, return_exceptions=True)
        for process in self.processes:
            if process.process.returncode is None:
                await process.terminate()
        # Escaped descendants of every command end with their session.
        reaped = 0
        for token in self._markers.values():
            reaped += await _kill_marked_until_gone(token)
        if reaped:
            record_diagnostic(
                "info",
                "runtime",
                "runtime.host_session_leftovers_reaped",
                "Core stopped processes Host commands left running when their session closed.",
                stage="host-session-close",
                outcome="success",
                metadata={"count": reaped},
            )


async def _owner_ended(owner: LeftoverOwner) -> bool:
    try:
        return await owner.ended()
    except Exception as caught_error:
        # Unknown is not ended: the processes stay until a later check.
        record_caught_exception(
            "runtime",
            "runtime.host_leftover_owner_unread",
            "The turn that owns a Host command's leftover processes could not be read.",
            caught_error,
            stage="host-leftover",
        )
        return False


async def _kill_marked_until_gone(token: str) -> int:
    """Kill marked processes, again for ones forked while the first pass ran."""

    total = 0
    for _ in range(5):
        killed = await asyncio.to_thread(kill_marked, token)
        total += killed
        if not killed:
            break
        await asyncio.sleep(0.05)
    return total


class ManagedHostRuntimeProcess(RuntimeBackendProcess):
    """A Host command the protected memory runner started in its job group."""

    def __init__(self, process) -> None:
        self.process = process
        self.stdout = process.stdout
        self.stderr = process.stderr

    async def write(self, data: bytes) -> None:
        if self.process.returncode is not None or self.process.stdin.is_closing():
            raise AutomationRuntimeError("process stdin is closed")
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def _release_pipes(self) -> None:
        """Close stdio a detached descendant kept open after the command exited.

        The descendant itself stays inside the job group, charged to its budget,
        until the session's verified cleanup removes the group.
        """

        deadline = asyncio.get_running_loop().time() + HOST_PIPE_RELEASE_SECONDS
        while not (self.stdout.at_eof() and self.stderr.at_eof()):
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(HOST_PIPE_EOF_POLL_SECONDS)
        await self.process.close()

    async def wait(self) -> int:
        code = await self.process.wait()
        await self.process.signal("KILL")
        await self._release_pipes()
        return code

    async def terminate(self) -> None:
        await self.process.signal("TERM")
        try:
            await asyncio.wait_for(self.process.wait(), timeout=2)
        except asyncio.TimeoutError:
            # diagnostic-expected: bounded escalation for a supervised host process.
            await self.process.signal("KILL")
            await self.process.wait()
        await self.process.signal("KILL")
        await self._release_pipes()


# An installed runner may be older than this Core and start a command in "/"
# when it cannot enter the folder. The runner also drops supplementary groups,
# so a folder Core may enter only through one stays closed to the command.
_ENTER_FOLDER = """cd -- "$1" 2>/dev/null || {
  printf 'The command was not run: cannot enter %s\\n' "$1" >&2
  exit 126
}
unset OLDPWD
shift
exec "$@"
"""


class ManagedHostRuntimeSession(HostRuntimeSession):
    """Host execution as Core's OS user; each command in its own protected group.

    A command is admitted through the Core-wide Host command queue and holds
    its memory reservation only while it, or anything it started, runs
    (docs/design/host-command-queue.md).
    """

    def __init__(
        self, workspace: Path, runner, memory_compute, project_id: str
    ) -> None:
        super().__init__(workspace)
        self.runner = runner
        self.memory_compute = memory_compute
        self.project_id = project_id
        self.jobs: dict[str, Any] = {}
        self._settling: set[asyncio.Task[None]] = set()

    @property
    def ended(self) -> bool:
        return False

    async def admit(
        self,
        process_id: str,
        *,
        execution_id: str,
        labels: dict[str, Any],
        on_queued=None,
    ) -> Any:
        job = await self.memory_compute.open_host_job(
            self.runner,
            job_id="command-" + execution_id,
            project_id=self.project_id,
            resource_kind=HOST_COMMAND_KIND,
            resource_id=execution_id,
            labels=labels,
            on_queued=on_queued,
        )
        if self._closed:
            # The session was replaced while this command waited in the queue.
            await finish_cleanup(job.close("cancelled"))
            raise AutomationRuntimeUnavailable(
                "The command session closed while this command waited; run it again."
            )
        self.jobs[process_id] = job
        return job

    async def release(self, process_id: str) -> None:
        """Give back the slot and memory of a command that never started."""

        job = self.jobs.pop(process_id, None)
        if job is not None:
            await finish_cleanup(job.close("failed"))

    async def run(
        self,
        process_id: str,
        command: str,
        cwd: str,
        extra_env: dict[str, str] | None = None,
    ) -> RuntimeBackendProcess:
        job = self.jobs.get(process_id)
        if job is None or job.ended:
            raise AutomationRuntimeUnavailable(
                "This Host command has no admitted protected group; run it again."
            )
        directory, environment = self._prepare(cwd, extra_env)
        process = await self.runner.spawn(
            job.job_id,
            [
                *("/bin/sh", "-c", _ENTER_FOLDER, "nebula-command", str(directory)),
                *("/bin/bash", "--noprofile", "--norc", "-c", command),
            ],
            str(directory),
            self._marked_environment(process_id, environment),
        )
        backend = ManagedHostRuntimeProcess(process)
        self.processes.append(backend)  # type: ignore[arg-type]
        return backend

    async def cancel_requested(self, process_id: str) -> bool:
        job = self.jobs.get(process_id)
        if job is None:
            return False
        current = await self.memory_compute.service.get_job(job.job_id)
        return bool((current.labels or {}).get("cancel_requested"))

    def settle_after_exit(
        self, process_id: str, owner: LeftoverOwner | None = None
    ) -> None:
        """Release the command's reservation once its group is empty.

        Processes left in the group are killed (``cgroup.kill``) once they
        are leftover: the command exited and ``owner``'s turn has ended.
        """

        job = self.jobs.get(process_id)
        if job is None:
            return
        task = create_diagnostic_task(
            self._settle(process_id, job, owner),
            feature="runtime",
            event_code="runtime.host_command_settle",
            failure_message="A Host command's memory could not be released yet.",
        )
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)

    async def _settle(self, process_id: str, job, owner=None) -> None:
        marked = False
        while not job.ended:
            read = True
            try:
                report = await self.runner.observe(job.job_id)
            except Exception as caught_error:
                # An unreadable group keeps its charge: releasing it could
                # leave an unseen process running without a reservation.
                record_caught_exception(
                    "runtime",
                    "runtime.host_command_unobserved",
                    "A Host command's group could not be read; its memory stays held.",
                    caught_error,
                    stage="host-command-settle",
                )
                report, read = {"populated": True}, False
            if not (report and report.get("populated")):
                break
            if read and not marked:
                # Detached processes (nohup, setsid, &) outlived the command.
                # They give up its slot, so an unread group is not marked.
                await self.memory_compute.service.mark_host_command(
                    job.job_id, detached=True
                )
                marked = True
                self.memory_compute.host_queue_changed()
            if owner is not None and await _owner_ended(owner):
                # Leftover: nothing can address these processes any more.
                count = report.get("process_count")
                await job.close("completed")
                await owner.reaped(count if isinstance(count, int) else None)
                break
            await asyncio.sleep(self.DETACHED_CHECK_SECONDS)
        self.jobs.pop(process_id, None)
        current = await self.memory_compute.service.get_job(job.job_id)
        await job.close(
            "cancelled"
            if (current.labels or {}).get("cancel_requested")
            else "completed"
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            for process in self.processes:
                if process.process.returncode is None:
                    await process.terminate()
        finally:
            for task in list(self._settling):
                task.cancel()
            await asyncio.gather(*self._settling, return_exceptions=True)
            jobs, self.jobs = list(self.jobs.values()), {}
            results = await asyncio.gather(
                *(job.close() for job in jobs if not job.ended),
                return_exceptions=True,
            )
            failure = next((r for r in results if isinstance(r, BaseException)), None)
            if failure is not None:
                raise failure


class ContainerRuntimeSession(RuntimeBackendSession):
    """A persistent, non-PTY OCI container used only through argv APIs."""

    _PROCESS_WRAPPER = (
        "import os,sys;"
        "pid=os.getpid();"
        "os.setpgid(0,0) if os.getpgrp()!=pid else None;"
        "open(sys.argv[1],'w',encoding='ascii').write(str(os.getpgrp()));"
        "os.execv('/bin/bash',['/bin/bash','--noprofile','--norc','-c',sys.argv[2]])"
    )

    def __init__(
        self,
        *,
        runner: ContainerSandboxRunner,
        container_name: str,
        lease: EgressLease | None,
    ) -> None:
        self.runner = runner
        self.container_name = container_name
        self.lease = lease
        self.memory_job = None
        self._closed = False

    @staticmethod
    def name_for_session(session_id: str) -> str:
        return "nebula-runtime-" + re.sub(r"[^a-z0-9]", "", session_id.lower())[:40]

    @classmethod
    async def start(cls, launch: SessionLaunch) -> "ContainerRuntimeSession":
        healthy, detail = await launch.runner.available()
        if not healthy:
            raise AutomationRuntimeUnavailable(detail)
        has_boundary = bool(launch.egress_rules or launch.egress_domains)
        if launch.loopback_only and has_boundary:
            raise AutomationRuntimeUnavailable(
                "loopback-only sessions cannot request an egress boundary"
            )
        network = SandboxNetwork.SCOPED if has_boundary else SandboxNetwork.NONE
        request = SandboxRequest(
            image=launch.image,
            trusted_local_image=True,
            command=[
                "/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                "while :; do sleep 3600 & wait $!; done",
            ],
            workspace=launch.workspace,
            workspace_access=launch.workspace_access,
            notebook_data_directory=launch.notebook_data_directory,
            network=network,
            execution_kind=(
                SandboxExecutionKind.NETWORK_TOOL
                if has_boundary
                else SandboxExecutionKind.LOCAL_TOOL
            ),
            container_user=launch.container_user,
            root_filesystem=SandboxRootFilesystem.READ_ONLY,
            egress_rules=list(launch.egress_rules),
            egress_domains=list(launch.egress_domains),
            egress_ports=list(launch.egress_ports),
            resolv_conf=launch.resolv_conf,
            start_egress_disabled=bool(has_boundary and not launch.network_granted),
            environment={
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "TERM": "dumb",
            },
            limits=launch.limits,
        )
        workspace = launch.runner._validate(request)
        container_name = cls.name_for_session(launch.session_id)
        if launch.runner.memory_compute is not None:
            if launch.project_id is None:
                raise AutomationRuntimeUnavailable(
                    "Managed sessions require a durable project identity"
                )
            memory_job = await launch.runner.memory_compute.open_persistent(
                launch.runner,
                request,
                job_id="session-" + launch.session_id,
                project_id=launch.project_id,
                resource_kind="automation_session",
                resource_id=launch.session_id,
                container_name=container_name,
                loopback_only=launch.loopback_only,
                vpn_config=launch.vpn_config,
            )
            result = cls(
                runner=launch.runner,
                container_name=container_name,
                lease=memory_job.guard.egress_lease,
            )
            result.memory_job = memory_job
            return result
        lease: EgressLease | None = None
        if has_boundary:
            if not launch.runner.egress_controller.certified:
                raise AutomationRuntimeUnavailable(
                    "project networking requires the certified egress helper"
                )
            lease = await launch.runner.egress_controller.acquire(
                runtime_argv=launch.runner._runtime_argv(),
                runtime_environment=_runtime_environment(),
                request=request,
                container_name=container_name,
                seccomp_profile=(
                    launch.runner.profile.seccomp_profile
                    if launch.runner.profile is not None
                    else None
                ),
                vpn_config=launch.vpn_config,
            )
        elif launch.loopback_only:
            # The prepared runtime image is digest-pinned and its loopback helper
            # was verified before this session was admitted. Use that same image
            # as the namespace owner so offline DAP does not depend on project
            # egress configuration.
            controller = ContainerEgressController(helper_image=launch.image)
            lease = await controller.acquire_loopback(
                runtime_argv=launch.runner._runtime_argv(),
                runtime_environment=_runtime_environment(),
                container_name=container_name,
                seccomp_profile=(
                    launch.runner.profile.seccomp_profile
                    if launch.runner.profile is not None
                    else None
                ),
            )
        try:
            argv = launch.runner._argv(
                request,
                workspace,
                container_name=container_name,
                network_mode=lease.network_mode if lease is not None else None,
            )
            run_index = argv.index("run")
            argv.insert(run_index + 1, "--detach")
            # A detached container monitor may inherit the Podman client's pipe
            # descriptors. Capture output in files so startup waits for the
            # client process, not EOF from the long-lived container.
            with (
                tempfile.TemporaryFile() as stdout_file,
                tempfile.TemporaryFile() as stderr_file,
            ):
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    env=_runtime_environment(),
                    start_new_session=True,
                )
                try:
                    await asyncio.wait_for(process.wait(), timeout=60)
                except asyncio.TimeoutError as exc:
                    if process.returncode is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            # diagnostic-expected: the runtime client exited between the check and signal.
                            pass
                    await process.wait()
                    raise AutomationRuntimeUnavailable(
                        "container runtime operation timed out"
                    ) from exc
                stdout_file.seek(0)
                stderr_file.seek(0)
                stdout = stdout_file.read(2_000_000)
                stderr = stderr_file.read(2_000_000)
            if process.returncode != 0:
                detail = (stderr or stdout).decode("utf-8", errors="replace").strip()
                raise AutomationRuntimeUnavailable(
                    "could not start automation container: "
                    + (detail or str(process.returncode))[:1_000]
                )
        except BaseException:
            await launch.runner._force_remove(container_name)
            if lease is not None:
                await lease.close()
            raise
        return cls(runner=launch.runner, container_name=container_name, lease=lease)

    @property
    def network_enabled(self) -> bool:
        return self.lease is not None and self.lease.enabled

    @property
    def ended(self) -> bool:
        """The container stopped by itself, for example at its memory limit."""
        return self.memory_job is not None and self.memory_job.task.done()

    @property
    def network_lost(self) -> bool:
        """The helper that owns this session's network stopped, as it does when
        its VPN tunnel ends. It cannot be started again inside this session."""
        process = getattr(self.lease, "process", None)
        return process is not None and process.returncode is not None

    async def enable_network(self) -> None:
        if self.lease is None:
            raise AutomationPolicyDenied(
                "project-scoped networking is unavailable for this frozen session"
            )
        await self.lease.enable()

    async def run(
        self,
        process_id: str,
        command: str,
        cwd: str,
        extra_env: dict[str, str] | None = None,
    ) -> RuntimeBackendProcess:
        if self._closed:
            raise AutomationRuntimeUnavailable("automation session is closed")
        if self.ended:
            raise AutomationRuntimeUnavailable(
                "This worker ended. Inspect its memory outcome and retry explicitly after changing the budget or workload."
            )
        wrapped = command
        if extra_env:
            exports = "; ".join(
                f"export {key}={shlex.quote(value)}" for key, value in extra_env.items()
            )
            wrapped = f"{exports}; {command}"
        pid_file = f"/tmp/nebula-process-{process_id}.pid"
        argv = [
            *self.runner._runtime_argv(),
            "exec",
            "--interactive",
            f"--workdir=/workspace/{cwd}" if cwd != "." else "--workdir=/workspace",
            self.container_name,
            "/usr/bin/python3",
            "-c",
            self._PROCESS_WRAPPER,
            pid_file,
            wrapped,
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_runtime_environment(),
                start_new_session=True,
            )
        except OSError as exc:
            raise AutomationRuntimeUnavailable(
                f"could not start command process: {exc}"
            ) from exc
        return _ContainerProcess(
            process=process,
            session=self,
            process_id=process_id,
            pid_file=pid_file,
        )

    async def _signal_process(self, pid_file: str, signal_name: str) -> None:
        read = await asyncio.create_subprocess_exec(
            *self.runner._runtime_argv(),
            "exec",
            self.container_name,
            "/bin/cat",
            pid_file,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_runtime_environment(),
        )
        stdout, _ = await _communicate(read, timeout=5)
        if read.returncode != 0:
            return
        value = stdout.decode("ascii", errors="ignore").strip()
        if not value.isdigit() or int(value) < 2:
            return
        send = await asyncio.create_subprocess_exec(
            *self.runner._runtime_argv(),
            "exec",
            self.container_name,
            "/usr/bin/kill",
            f"-{signal_name}",
            "--",
            f"-{value}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=_runtime_environment(),
        )
        try:
            await asyncio.wait_for(send.wait(), timeout=5)
        except asyncio.TimeoutError:
            # diagnostic-expected: helper shutdown escalates after the bounded wait.
            send.kill()
            await send.wait()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.memory_job is not None:
            # A worker that already ended recorded its own outcome; repeating
            # its failure here would keep the next command from a new one.
            if not self.ended:
                await self.memory_job.close()
            self.lease = None
            return
        try:
            await self.runner._force_remove(self.container_name)
        finally:
            if self.lease is not None:
                await self.lease.close()
                self.lease = None


# Scope settings that decide which tools a model is offered. They do not change
# what a running session may reach, so saving one must not replace the session
# and end its background commands. Anything not listed counts as the boundary.
_NOT_BOUNDARY = frozenset(
    {
        "revision",
        "updated_at",
        "tool_suggestions",
        "on_demand_tools",
        "web_search",
        "web_search_discloses_scope",
        "always_loaded_tools",
    }
)


def _same_boundary(before: ScopePolicy | None, after: ScopePolicy | None) -> bool:
    if before is None or after is None:
        return before is after
    return before.model_dump(exclude=set(_NOT_BOUNDARY)) == after.model_dump(
        exclude=set(_NOT_BOUNDARY)
    )


@dataclass
class _Capture:
    path: Path
    observed: int = 0
    retained: int = 0
    truncated: bool = False

    async def drain(self, stream: asyncio.StreamReader) -> None:
        with self.path.open("wb") as output:
            while True:
                chunk = await stream.read(64 * 1024)
                if not chunk:
                    break
                self.observed += len(chunk)
                remaining = max(0, MAX_CAPTURE_BYTES - self.retained)
                if remaining:
                    kept = chunk[:remaining]
                    output.write(kept)
                    output.flush()
                    self.retained += len(kept)
                if len(chunk) > remaining:
                    self.truncated = True
            output.flush()
            os.fsync(output.fileno())


@dataclass
class _ManagedProcess:
    execution: CommandExecution
    backend: RuntimeBackendProcess
    stdout: _Capture
    stderr: _Capture
    capture_directory: Path | None = None
    stdout_offset: int = 0
    stderr_offset: int = 0
    forced_status: CommandExecutionStatus | None = None
    drain_tasks: tuple[asyncio.Task[None], asyncio.Task[None]] | None = None
    final_task: asyncio.Task[CommandExecution] | None = None
    finalize_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Saved passwords this process received (as environment or input); its
    # captured output has each one put back as a placeholder.
    secrets: dict[str, str] = field(default_factory=dict)


@dataclass
class _ManagedSession:
    entity: AutomationSession
    policy: AutomationProjectPolicy
    scope: ScopePolicy | None
    backend: RuntimeBackendSession
    workspace: Path
    processes: dict[str, _ManagedProcess] = field(default_factory=dict)
    used_approval_ids: set[str] = field(default_factory=set)
    scope_expiry_task: asyncio.Task[None] | None = None
    # Commands between session lookup and process registration (Host queue
    # waits included). A handoff never closes a session while this is above 0.
    active_uses: int = 0


SessionFactory = Callable[[SessionLaunch], Awaitable[RuntimeBackendSession]]
RuntimeResolver = Callable[[str], Awaitable[Any]]
CachedRuntimeProvider = Callable[[], dict[str, Any] | None]
# Product binds ChatService.continue_after_tool_callback (a coroutine
# function); tests may bind a plain function. Both are awaited to completion.
ProcessTerminalObserver = MaybeAsync[[str], object]


def resolve_callback_origin(*, host: str, port: int, tls: bool = False) -> str:
    """Public Core origin tools use to POST background results over LAN."""

    configured = (os.getenv("NEBULA_CALLBACK_ORIGIN") or "").rstrip("/")
    if configured:
        return configured
    bind = host.strip()
    if bind in {"0.0.0.0", "::", "[::]"}:
        bind = _first_lan_ipv4() or "127.0.0.1"
    if ":" in bind and not bind.startswith("["):
        bind = f"[{bind}]"
    scheme = "https" if tls else "http"
    return f"{scheme}://{bind}:{port}"


def _first_lan_ipv4() -> str | None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("1.1.1.1", 80))
        address = probe.getsockname()[0]
    except (
        OSError
    ):  # diagnostic-expected: no routable LAN address; callers fall back to loopback
        return None
    finally:
        probe.close()
    if address.startswith("127."):
        return None
    return address


class AutomationRuntimeManager:
    """Own runtime sessions, approvals, process I/O, and immutable output."""

    def __init__(
        self,
        *,
        store: NebulaStore,
        artifact_store: ArtifactStore,
        data_root: str | Path,
        workspace_resolver: MaybeAsync[[str], Path],
        runtime_image: str | None = None,
        runtime_resolver: RuntimeResolver | None = None,
        cached_runtime_provider: CachedRuntimeProvider | None = None,
        session_factory: SessionFactory | None = None,
        credential_store: CredentialStore | None = None,
        callback_origin: str | None = None,
        process_terminal_observer: ProcessTerminalObserver | None = None,
    ) -> None:
        if runtime_image is None and runtime_resolver is None:
            raise ValueError("automation runtime requires an image or Kali resolver")
        if (
            runtime_image is not None
            and _IMAGE_PATTERN.fullmatch(runtime_image) is None
        ):
            raise ValueError(
                "automation runtime image must be repository@sha256:digest"
            )
        self.store = store
        self.artifact_store = artifact_store
        self.data_root = Path(data_root).expanduser().resolve()
        from .memory_budget import MemoryBudgetService
        from .memory_runtime import MemoryComputeController

        self.memory_compute = MemoryComputeController(
            MemoryBudgetService(store.database), self.data_root
        )
        self.workspace_resolver = workspace_resolver
        self.runtime_image = runtime_image or ""
        self.runtime_digest = runtime_image.rsplit("@", 1)[1] if runtime_image else ""
        self.runtime_resolver = runtime_resolver
        self.cached_runtime_provider = cached_runtime_provider
        self.session_factory = session_factory or ContainerRuntimeSession.start
        self.credential_store = credential_store
        self.callback_origin = (
            callback_origin or os.getenv("NEBULA_CALLBACK_ORIGIN") or ""
        ).rstrip("/")
        self.process_terminal_observer = process_terminal_observer
        self.capture_root = self.data_root / "automation-runtime" / "captures"
        self.capture_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.capture_root.chmod(0o700)
        self._sessions: dict[str, _ManagedSession] = {}
        self._owner_sessions: dict[tuple[str, str, str], str] = {}
        self._processes: dict[str, _ManagedProcess] = {}
        # Serializes container session starts, which share runner preparation.
        self._session_lock = asyncio.Lock()
        # One lock per owner: a session waiting for memory never blocks others.
        self._owner_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self._inventory: list[dict[str, str]] = []
        self._prepared_runner_profile_id: str | None = None
        self._prepared_runner_profile_revision: int | None = None
        # Set once Core begins stopping. Processes it tears down then end as
        # INTERRUPTED, the state a crash leaves after the next startup, and
        # their owners are not woken mid-teardown: the next boot reconciles
        # both cases through the same path.
        self._stopping = False
        # Set by Core: background clean-up waits until startup has finished.
        self.startup_complete: asyncio.Event | None = None
        self._observation_task: asyncio.Task | None = None
        self._refresh_cached_runtime()

    def bind_process_terminal_observer(
        self, observer: ProcessTerminalObserver | None
    ) -> None:
        """Notify an owner after a durable background process becomes terminal."""

        self.process_terminal_observer = observer

    @property
    def binary_inventory(self) -> tuple[dict[str, str], ...]:
        return tuple(dict(item) for item in self._inventory)

    def _refresh_cached_runtime(self) -> bool:
        if self.cached_runtime_provider is None:
            return bool(self.runtime_image)
        cached = self.cached_runtime_provider()
        if cached is None:
            return False
        image = cached.get("image")
        digest = cached.get("digest")
        inventory = cached.get("inventory")
        if (
            not isinstance(image, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", image) is None
            or digest != image
            or not isinstance(inventory, list)
        ):
            return False
        self.runtime_image = image
        self.runtime_digest = digest
        self._prepared_runner_profile_id = (
            str(cached.get("runner_profile_id") or "") or None
        )
        revision = cached.get("runner_profile_revision")
        self._prepared_runner_profile_revision = (
            revision if isinstance(revision, int) else None
        )
        self._inventory = [
            {str(key): str(value) for key, value in item.items()}
            for item in inventory
            if isinstance(item, dict)
        ]
        return True

    async def startup(self) -> None:
        # Only readable records: one unreadable row must not keep Core from
        # starting and settling the others.
        active_sessions = list(
            [
                item
                async for item in self.store.iter_readable_entities(
                    AutomationSession,
                    {
                        "status": [
                            AutomationSessionStatus.STARTING.value,
                            AutomationSessionStatus.READY.value,
                            AutomationSessionStatus.CLOSING.value,
                        ]
                    },
                )
            ]
        )
        cleanup_limit = asyncio.Semaphore(8)

        async def cleanup(session: AutomationSession) -> str:
            async with cleanup_limit:
                return await self._cleanup_orphan_session(session)

        cleanup_details = await asyncio.gather(
            *(cleanup(item) for item in active_sessions)
        )
        for session, cleanup_detail in zip(
            active_sessions, cleanup_details, strict=True
        ):
            (
                await self.store.update(
                    AutomationSession,
                    session.id,
                    {
                        "status": AutomationSessionStatus.INTERRUPTED,
                        "completed_at": utc_now(),
                        "failure_detail": cleanup_detail,
                    },
                    expected_revision=session.revision,
                )
            )

        async for execution in self.store.iter_readable_entities(
            CommandExecution,
            {
                "status": [
                    CommandExecutionStatus.QUEUED.value,
                    CommandExecutionStatus.RUNNING.value,
                    CommandExecutionStatus.WAITING_APPROVAL.value,
                ]
            },
        ):
            (
                await self.store.update(
                    CommandExecution,
                    execution.id,
                    {
                        "status": CommandExecutionStatus.INTERRUPTED,
                        "completed_at": utc_now(),
                        "error": "Core restarted before the process completed",
                    },
                    expected_revision=execution.revision,
                )
            )
        await self._reap_orphaned_host_processes()
        # This process has started no tool yet, so every tool observation open
        # now belongs to a Core process that ended. There can be hundreds of
        # thousands of them: even listing them must not hold up the project.
        started_before = utc_now()
        await asyncio.to_thread(self._sweep_stale_captures)
        self._observation_task = create_diagnostic_task(
            self._close_abandoned_observations(
                started_before,
                {
                    session.id: detail
                    for session, detail in zip(active_sessions, cleanup_details)
                },
            ),
            feature="runtime",
            event_code="runtime.workspace_observations_unsettled",
            failure_message="Workspace observations left by a previous Core process could not all be closed; the next start continues.",
            name="nebula-abandoned-observations",
        )

    async def _close_abandoned_observations(
        self, started_before: datetime, teardowns: dict[str, str]
    ) -> None:
        """Close tool observations left open by the Core process that died.

        Runs after startup, newest first, in small transactions; a stop or a
        handoff keeps what is done and the next owner continues. One stays open
        only while its command may have outlived its caller.
        """

        if self.startup_complete is not None:
            await self.startup_complete.wait()
        provenance = WorkspaceProvenanceService(self.store)
        with self.store.database.read_only():
            abandoned = await provenance.open_tool_observations()
        if not abandoned:
            return
        surviving = await asyncio.to_thread(marked_identities, HOST_COMMAND_MARKER)
        for start in range(0, len(abandoned), OBSERVATION_READ_CHUNK):
            chunk = abandoned[start : start + OBSERVATION_READ_CHUNK]
            try:
                live = await self._calls_with_live_commands(
                    [call_id for _id, call_id in chunk], surviving, teardowns
                )
            except LeaseLost:
                raise
            except Exception as caught_error:
                self._record_unsettled_observation(caught_error)
                continue
            due = [item for item, call_id in chunk if call_id not in live]
            for first in range(0, len(due), OBSERVATION_CLOSE_BATCH):
                batch = due[first : first + OBSERVATION_CLOSE_BATCH]
                try:
                    await provenance.abandon(
                        batch, "owner_process_ended", started_before=started_before
                    )
                except LeaseLost:
                    raise
                except Exception:  # diagnostic-expected: one changed or unreadable record fails its batch; each is tried alone and recorded
                    failed = 0
                    for observation_id in batch:
                        try:
                            await provenance.abandon(
                                [observation_id],
                                "owner_process_ended",
                                started_before=started_before,
                            )
                        except LeaseLost:
                            raise
                        except Exception as caught_error:
                            failed += 1
                            self._record_unsettled_observation(caught_error)
                            if failed == len(batch) and failed > 1:
                                # Nothing can be written now, so neither can
                                # the rest; the next start continues.
                                raise
                # A project worker's transactions queue on its ownership row;
                # other work gets its turn after each batch.
                await asyncio.sleep(0)

    @staticmethod
    def _record_unsettled_observation(error: Exception) -> None:
        record_caught_exception(
            "runtime",
            "runtime.workspace_observation_unsettled",
            "A workspace observation left by a previous Core process could not be closed; the next start retries.",
            error,
            stage="workspace-provenance",
        )

    async def _calls_with_live_commands(
        self, call_ids: list[str], surviving: set[str], teardowns: dict[str, str]
    ) -> set[str]:
        """The calls whose command may have outlived its caller.

        Read for many calls at once, because each read by call scans every
        command of the project, and read-only, so the project's writers never
        wait for it.
        """

        payload = EntityRow.payload
        call_id = payload["metadata"]["tool_call_id"].as_string()
        command = (payload["session_id"].as_string(), payload["process_id"].as_string())
        commands: list[tuple[str, str, str]] = []
        sessions: dict[str, tuple[str, str, str | None]] = {}

        def chunks(values: set[str]) -> list[list[str]]:
            items = sorted(values)
            return [items[at : at + 500] for at in range(0, len(items), 500)]

        with self.store.database.read_only():
            async with self.store.database.session() as session:
                commands += (
                    await session.execute(
                        select(call_id, *command).where(
                            EntityRow.kind == CommandExecution.entity_kind,
                            call_id.in_(call_ids),
                        )
                    )
                ).tuples()
                # process_io works on a command that an earlier call started.
                polled: dict[str, list[str]] = {}
                for ids in chunks(set(call_ids) - {owner for owner, *_ in commands}):
                    for owner, process_id in await session.execute(
                        select(
                            EntityRow.id, payload["arguments"]["process_id"].as_string()
                        ).where(
                            EntityRow.kind == ToolCall.entity_kind,
                            EntityRow.id.in_(ids),
                        )
                    ):
                        if process_id:
                            polled.setdefault(
                                self._execution_id(process_id), []
                            ).append(owner)
                for ids in chunks(set(polled)):
                    for execution_id, session_id, process_id in await session.execute(
                        select(EntityRow.id, *command).where(
                            EntityRow.kind == CommandExecution.entity_kind,
                            EntityRow.id.in_(ids),
                        )
                    ):
                        commands += [
                            (owner, session_id, process_id)
                            for owner in polled[execution_id]
                        ]
                for ids in chunks({session_id for _, session_id, _ in commands}):
                    for session_id, mode, status, detail in await session.execute(
                        select(
                            EntityRow.id,
                            payload["execution_mode"].as_string(),
                            payload["status"].as_string(),
                            payload["failure_detail"].as_string(),
                        ).where(
                            EntityRow.kind == AutomationSession.entity_kind,
                            EntityRow.id.in_(ids),
                        )
                    ):
                        sessions[session_id] = (mode, status, detail)

        live: set[str] = set()
        for owner, session_id, process_id in commands:
            mode, status, detail = sessions.get(session_id, ("host", "", None))
            # Without its session, only a live marked process counts.
            if mode == "host":
                if process_id in surviving or not marker_supported():
                    live.add(owner)
                continue
            if status != AutomationSessionStatus.INTERRUPTED.value:
                continue
            if session_id not in teardowns:
                # An earlier start could not verify this teardown; try again.
                try:
                    teardowns[session_id] = (
                        ORPHAN_TORN_DOWN
                        if detail == ORPHAN_TORN_DOWN
                        else await self._cleanup_orphan_session(
                            await self.store.get(AutomationSession, session_id)
                        )
                    )
                except LeaseLost:
                    raise
                except Exception as caught_error:
                    # Only this session's commands stay unproven.
                    self._record_unsettled_observation(caught_error)
                    teardowns[session_id] = "unreadable"
            if teardowns[session_id] != ORPHAN_TORN_DOWN:
                live.add(owner)
        return live

    async def _stop_closing_observations(self) -> None:
        task = self._observation_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _reap_orphaned_host_processes(self) -> int:
        """Kill Host command processes whose launching Core process has ended.

        A worker that crashed or was evicted leaves its commands, and anything
        they detached, running with no owner. Only processes whose marker names
        a launcher that has ended and a command in this Core's store are
        killed, so another live worker or another Core on this host is never
        touched.
        """

        orphans = await asyncio.to_thread(orphaned_marked, HOST_COMMAND_MARKER)
        reaped = 0
        for token in orphans:
            process_id = token.split(":", 1)[1].rsplit("@", 1)[0]
            try:
                await self.store.get(CommandExecution, self._execution_id(process_id))
            except NotFoundError:
                # diagnostic-expected: another Core's command, or a deleted one.
                continue
            except Exception as caught_error:
                # Unreadable here (another project's worker owns it): leave it.
                record_caught_exception(
                    "runtime",
                    "runtime.host_orphan_unread",
                    "An orphaned Host command could not be matched to this Core.",
                    caught_error,
                    stage="host-orphan-sweep",
                )
                continue
            reaped += await _kill_marked_until_gone(token)
        if reaped:
            record_diagnostic(
                "info",
                "runtime",
                "runtime.host_orphans_reaped",
                "Core stopped Host command processes a previous Core process left running.",
                stage="host-orphan-sweep",
                outcome="success",
                metadata={"count": reaped, "item_count": len(orphans)},
            )
        return reaped

    def _sweep_stale_captures(self) -> int:
        """Remove capture directories whose launching Core process has ended.

        Every project worker shares this root, so another live worker's
        running commands are here too; see ``capture_ownership``.
        """

        live = {
            process.capture_directory
            for process in self._processes.values()
            if process.capture_directory is not None
        }
        removed = 0
        try:
            entries = list(self.capture_root.iterdir())
        except OSError as caught_error:
            record_caught_exception(
                "runtime",
                "runtime.capture_sweep_failed",
                "The command capture root could not be listed.",
                caught_error,
                stage="capture-cleanup",
            )
            return 0
        for entry in entries:
            if entry in live:
                continue
            try:
                if not abandoned_capture(entry):
                    continue
                shutil.rmtree(entry)
            except FileNotFoundError:
                # diagnostic-expected: its owner or another worker's sweep removed it.
                continue
            except OSError as caught_error:
                record_caught_exception(
                    "runtime",
                    "runtime.capture_cleanup_failed",
                    "A stale command capture directory could not be removed.",
                    caught_error,
                    stage="capture-cleanup",
                )
                continue
            removed += 1
        return removed

    def _discard_capture(self, process: _ManagedProcess) -> None:
        """Delete a command's capture directory once nothing reads it."""

        directory = process.capture_directory
        if directory is None:
            return
        process.capture_directory = None
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            # diagnostic-expected: the capture directory was already gone.
            return
        except OSError as caught_error:
            record_caught_exception(
                "runtime",
                "runtime.capture_cleanup_failed",
                "A command capture directory could not be removed.",
                caught_error,
                stage="capture-cleanup",
            )

    async def _cleanup_orphan_session(self, session: AutomationSession) -> str:
        try:
            profile = await self.store.get(
                StoredRunnerProfile, session.runner_profile_id
            )
        except NotFoundError:
            # diagnostic-expected: deleted runner state is returned to startup recovery.
            return "Core restarted; runtime teardown skipped because its runner was removed"
        except CorruptRecordError:
            # diagnostic-expected: the store recorded the unreadable runner; startup still settles this session.
            return "Core restarted; runtime teardown skipped because its runner record is unreadable"
        if profile.revision != session.runner_profile_revision:
            return "Core restarted; runtime teardown skipped because its runner changed"
        try:
            runner = self._runner(profile, helper_image=session.runtime_image)
            healthy, detail = await runner.available()
            if not healthy:
                return (
                    "Core restarted; runtime teardown skipped because its runner "
                    f"could not be re-verified: {detail[:2_000]}"
                )
            container_name = ContainerRuntimeSession.name_for_session(session.id)
            await runner._force_remove(container_name)
            await runner._force_remove(f"{container_name}-egress")
        except Exception as exc:
            # diagnostic-expected: orphan cleanup detail is durably returned to reconciliation.
            return f"Core restarted; runtime teardown failed: {str(exc)[:2_000]}"
        return ORPHAN_TORN_DOWN

    def begin_stopping(self) -> None:
        """Mark Core as stopping before any component starts tearing down.

        Owners cancel their work before this runtime's own shutdown runs; a
        command stopped from then on is interrupted by Core, not cancelled.
        """

        self._stopping = True
        if self._observation_task is not None:
            self._observation_task.cancel()

    def _stop_status(self) -> CommandExecutionStatus:
        """How a command Core terminates ends: interrupted while Core stops.

        Core stopping is not a decision about the command; it takes the state
        a crash leaves after the next startup. Otherwise the caller or the
        operator chose to stop it.
        """

        return (
            CommandExecutionStatus.INTERRUPTED
            if self._stopping
            else CommandExecutionStatus.CANCELLED
        )

    async def shutdown(self) -> None:
        self.begin_stopping()
        await self._stop_closing_observations()
        await asyncio.gather(
            *(self.close_session(session_id) for session_id in list(self._sessions)),
            return_exceptions=True,
        )

    async def project_policy(
        self, engagement_id: str, *, transaction: StoreTransaction | None = None
    ) -> AutomationProjectPolicy:
        if transaction is not None:
            from .database import EntityRow

            # Serialize first-policy creation with other admissions for this
            # project, keeping it in the caller's atomic unit of work.
            await transaction.session.get(
                EntityRow, engagement_id, with_for_update=True, populate_existing=True
            )
        (await self.store.get(Engagement, engagement_id))
        policy_id = str(
            uuid5(NAMESPACE_URL, f"nebula:automation-policy:{engagement_id}")
        )
        try:
            return await self.store.get(AutomationProjectPolicy, policy_id)
        except NotFoundError:
            # diagnostic-expected: first access creates the deterministic default policy.
            if transaction is not None:
                default = AutomationProjectPolicy(
                    id=policy_id, engagement_id=engagement_id
                )
                await transaction.add(default)
                return default
            async with self.store.transaction(immediate=True) as creation:
                return await self.project_policy(engagement_id, transaction=creation)

    async def notebook_data_directory(self, engagement_id: str) -> Path:
        """Private project environment mount for the namespace-mapped container UID."""

        (await self.store.get(Engagement, engagement_id))
        key = hashlib.sha256(engagement_id.encode("utf-8")).hexdigest()[:32]
        parent = self.data_root / "notebooks" / "envs" / key
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory = parent / "docker"
        directory.mkdir(mode=0o777, exist_ok=True)
        # Parent directories remain owner-only. The bind root is writable by
        # the isolated UID, which can differ under rootless Docker and Podman.
        directory.chmod(0o777)
        return directory

    async def update_project_policy(
        self,
        engagement_id: str,
        *,
        approval_policy: AutomationApprovalPolicy,
        network_enabled: bool,
        runner_profile_id: str | None,
        vpn_profile_id: str | None = None,
        max_timeout_ms: int,
        expected_revision: int | None = None,
        execution_mode: Literal["docker", "host"] | None = None,
        host_access_acknowledged: bool = False,
    ) -> AutomationProjectPolicy:
        current = await self.project_policy(engagement_id)
        selected_mode = execution_mode or current.execution_mode
        if selected_mode == "host" and not (
            host_access_acknowledged or current.host_access_acknowledged
        ):
            raise AutomationPolicyDenied(
                "Acknowledge host filesystem and network access before enabling Host mode"
            )
        if selected_mode == "host" and (
            os.name != "posix" or not Path("/bin/bash").is_file()
        ):
            raise AutomationRuntimeUnavailable(
                "Host mode requires a POSIX host with /bin/bash"
            )
        if selected_mode == "docker" and runner_profile_id is not None:
            runner = await self.store.get(StoredRunnerProfile, runner_profile_id)
            if not runner.enabled or not runner.healthy:
                raise AutomationRuntimeUnavailable(
                    "selected runner is not verified healthy"
                )
        if selected_mode == "docker" and vpn_profile_id is not None:
            if not network_enabled:
                raise AutomationRuntimeUnavailable(
                    "enable project networking before selecting a VPN profile"
                )
            vpn = await self.store.get(VpnProfile, vpn_profile_id)
            from .runtime_credential_access import credential_available_async

            if self.credential_store is None or not await credential_available_async(
                self.credential_store, vpn.secret_ref, purpose="vpn", profile_id=vpn.id
            ):
                raise AutomationRuntimeUnavailable(
                    "selected VPN profile is unavailable"
                )
        return await self.store.update(
            AutomationProjectPolicy,
            current.id,
            {
                "approval_policy": approval_policy,
                "execution_mode": selected_mode,
                "host_access_acknowledged": (
                    host_access_acknowledged or current.host_access_acknowledged
                ),
                "network_enabled": network_enabled,
                "runner_profile_id": runner_profile_id,
                "vpn_profile_id": vpn_profile_id,
                "max_timeout_ms": max_timeout_ms,
            },
            expected_revision=expected_revision or current.revision,
        )

    async def project_runtime_digest(self, engagement_id: str) -> str:
        if (await self.project_policy(engagement_id)).execution_mode == "host":
            identity = (
                f"host-v1:{platform.node()}:{platform.system()}:{os.getuid()}:/bin/bash"
            )
            return "sha256:" + hashlib.sha256(identity.encode()).hexdigest()
        if not self.runtime_digest:
            # The host process prepares the image; a worker that was already
            # running learns of it only from the saved record.
            self._refresh_cached_runtime()
        return self.runtime_digest

    async def runtime_info(
        self, *, engagement_id: str | None = None
    ) -> AutomationRuntimeInfo:
        if (
            engagement_id
            and (await self.project_policy(engagement_id)).execution_mode == "host"
        ):
            policy = await self.project_policy(engagement_id)
            ready = (
                policy.host_access_acknowledged
                and os.name == "posix"
                and Path("/bin/bash").is_file()
            )
            return AutomationRuntimeInfo(
                configured=True,
                ready=ready,
                digest=(await self.project_runtime_digest(engagement_id)),
                runner_profile_id="host",
                detail=(
                    "Host mode: commands run as the Core OS user with host filesystem and network access"
                    if ready
                    else "Acknowledge host filesystem and network access in Project settings"
                    if not policy.host_access_acknowledged
                    else "Host mode requires POSIX and /bin/bash"
                ),
            )
        prepared = self._refresh_cached_runtime()
        profiles = [
            item
            for item in (
                await self.store.list_entities(StoredRunnerProfile, limit=1_000)
            )
            if item.enabled and item.healthy
        ]
        if not profiles:
            return AutomationRuntimeInfo(
                configured=True,
                ready=False,
                image=self.runtime_image or None,
                digest=self.runtime_digest or None,
                detail="no verified healthy container runner is configured",
            )
        profile = next(
            (
                item
                for item in profiles
                if item.id == self._prepared_runner_profile_id
                and item.revision == self._prepared_runner_profile_revision
            ),
            sorted(profiles, key=lambda item: (item.created_at, item.id))[0],
        )
        if not prepared:
            return AutomationRuntimeInfo(
                configured=True,
                ready=False,
                image=self.runtime_image or None,
                digest=self.runtime_digest or None,
                runner_profile_id=profile.id,
                detail="the existing Kali headless runtime has not been prepared",
                inventory=list(self._inventory),
            )
        runner = self._runner(profile)
        healthy, detail = await runner.available()
        if healthy and self.cached_runtime_provider is not None:
            present, problem = await runner.image_present(self.runtime_image)
            if not present:
                healthy = False
                detail = KALI_IMAGE_MISSING_DETAIL if present is False else problem
        return AutomationRuntimeInfo(
            configured=True,
            ready=healthy and prepared,
            image=self.runtime_image or None,
            digest=self.runtime_digest or None,
            runner_profile_id=profile.id,
            detail=(
                detail
                if not healthy
                else "verified prepared Kali headless image is ready"
                if prepared
                else "the existing Kali headless runtime has not been prepared"
            ),
            inventory=list(self._inventory),
        )

    async def prepare(self) -> AutomationRuntimeInfo:
        if self.runtime_resolver is not None:
            # Only the oldest project is needed to resolve the shared image.
            engagements = await self.store.list_entities(Engagement, limit=1)
            if not engagements:
                return AutomationRuntimeInfo(
                    configured=True,
                    ready=False,
                    detail="create a project before preparing the Kali runtime",
                )
            resolution = await self.runtime_resolver(engagements[0].id)
            image = resolution.image
            self.runtime_image = image.resolved_reference
            self.runtime_digest = image.digest
            self._prepared_runner_profile_id = resolution.profile.id
            self._prepared_runner_profile_revision = resolution.profile.revision
            self._inventory = [
                {"name": name, "path": path, "version": version}
                for name, path, version in image.binary_inventory
            ]
            return AutomationRuntimeInfo(
                configured=True,
                ready=True,
                image=self.runtime_image,
                digest=self.runtime_digest,
                runner_profile_id=resolution.profile.id,
                detail=image.detail,
                inventory=list(self._inventory),
            )
        info = await self.runtime_info()
        if not info.ready or info.runner_profile_id is None:
            return info
        profile = await self.store.get(StoredRunnerProfile, info.runner_profile_id)
        runner = self._runner(profile)
        stdout, stderr, code = await runner._capture(
            "image", "inspect", self.runtime_image, "--format", "{{json .}}"
        )
        if code != 0:
            process = await asyncio.create_subprocess_exec(
                *runner._runtime_argv(),
                "pull",
                self.runtime_image,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_runtime_environment(),
                start_new_session=True,
            )
            try:
                pulled_stdout, pulled_stderr = await _communicate(
                    process, timeout=1_800
                )
            except asyncio.CancelledError:
                if process.returncode is None:
                    process.terminate()
                    await process.wait()
                raise
            if process.returncode != 0:
                detail = (pulled_stderr or pulled_stdout).decode(
                    "utf-8", errors="replace"
                )
                return info.model_copy(
                    update={
                        "ready": False,
                        "detail": "pinned automation image preparation failed: "
                        + (detail.strip() or str(process.returncode))[:1_000],
                    }
                )
            stdout, stderr, code = await runner._capture(
                "image", "inspect", self.runtime_image, "--format", "{{json .}}"
            )
            if code != 0:
                return info.model_copy(
                    update={
                        "ready": False,
                        "detail": "pinned image could not be verified after preparation: "
                        + (stderr or stdout or str(code))[:1_000],
                    }
                )
        request = SandboxRequest(
            image=self.runtime_image,
            command=["/bin/cat", "/opt/nebula/runtime-inventory.json"],
            workspace=self.data_root,
            workspace_access=SandboxWorkspaceAccess.NONE,
            limits=SandboxLimits(timeout_seconds=30, output_bytes=2_000_000),
        )
        try:
            result = await runner.run(request)
            payload = json.loads(result.stdout)
            inventory = payload.get("binaries", []) if isinstance(payload, dict) else []
            if not isinstance(inventory, list):
                raise ValueError("runtime inventory binaries must be an array")
            self._inventory = [
                {str(key): str(value) for key, value in item.items()}
                for item in inventory
                if isinstance(item, dict)
            ][:10_000]
        except (ValueError, json.JSONDecodeError, SandboxUnavailable) as exc:
            # diagnostic-expected: readiness reports the verified inventory failure to callers.
            return info.model_copy(
                update={
                    "ready": False,
                    "detail": f"runtime inventory verification failed: {exc}",
                }
            )
        return info.model_copy(
            update={
                "ready": True,
                "detail": "pinned runtime verified",
                "inventory": self._inventory,
            }
        )

    async def session(
        self,
        *,
        engagement_id: str,
        owner_kind: Literal["chat", "mission", "harness", "api", "notebook"],
        owner_id: str,
    ) -> AutomationSession:
        try:
            managed = await self._get_or_create_session(
                engagement_id=engagement_id, owner_kind=owner_kind, owner_id=owner_id
            )
        except MemoryAdmissionTimeout as error:
            raise AutomationRuntimeUnavailable(str(error)) from error
        return managed.entity

    async def run_command(
        self,
        *,
        engagement_id: str,
        owner_kind: Literal["chat", "mission", "harness", "api", "notebook"],
        owner_id: str,
        request: RunCommandRequest,
        approval: Approval | None = None,
        requested_by: str = "agent",
        tool_call_id: str | None = None,
        chat_session_id: str | None = None,
        chat_turn_id: str | None = None,
        chat_origin: bool = False,
        expected_execution_mode: Literal["docker", "host"] | None = None,
    ) -> CommandResult:
        # Resolved before anything starts: an unknown name refuses the call.
        saved = await saved_credentials_in(self.store, None, request.command)
        try:
            managed = await self._get_or_create_session(
                engagement_id=engagement_id,
                owner_kind=owner_kind,
                owner_id=owner_id,
                chat_origin=chat_origin and chat_session_id is not None,
                needs_network=request.network == AutomationNetworkMode.PROJECT_SCOPE,
            )
        except MemoryAdmissionTimeout as error:
            raise AutomationRuntimeUnavailable(str(error)) from error
        # Counted before any await so a handoff release cannot interleave.
        managed.active_uses += 1
        try:
            return await self._run_command_in_session(
                managed,
                engagement_id=engagement_id,
                owner_kind=owner_kind,
                owner_id=owner_id,
                request=request,
                approval=approval,
                requested_by=requested_by,
                tool_call_id=tool_call_id,
                chat_session_id=chat_session_id,
                chat_turn_id=chat_turn_id,
                chat_origin=chat_origin,
                expected_execution_mode=expected_execution_mode,
                saved=saved,
            )
        finally:
            managed.active_uses -= 1

    async def _run_command_in_session(
        self,
        managed: _ManagedSession,
        *,
        engagement_id: str,
        owner_kind: Literal["chat", "mission", "harness", "api", "notebook"],
        owner_id: str,
        request: RunCommandRequest,
        approval: Approval | None,
        requested_by: str,
        tool_call_id: str | None,
        chat_session_id: str | None,
        chat_turn_id: str | None,
        chat_origin: bool,
        expected_execution_mode: Literal["docker", "host"] | None,
        saved: dict[str, str] | None = None,
    ) -> CommandResult:
        saved = saved or {}
        if (
            expected_execution_mode
            and managed.policy.execution_mode != expected_execution_mode
        ):
            raise AutomationPolicyDenied(
                "Project execution mode changed; start a new session"
            )
        if managed.policy.execution_mode == "host":
            request = request.model_copy(update={"network": AutomationNetworkMode.HOST})
            directory = Path(request.cwd).expanduser()
            workspace = getattr(managed.backend, "workspace", None)
            if not directory.is_absolute() and workspace is not None:
                directory = Path(workspace) / directory
            refusal = await command_guard_refusal(request.command, directory)
            if refusal:
                raise AutomationPolicyDenied(refusal)
        else:
            path = Path(request.cwd)
            if path.is_absolute() or ".." in path.parts:
                raise AutomationPolicyDenied(
                    "cwd must be a folder inside the project workspace, written "
                    "relative to it; use '.' for the workspace itself"
                )
        timeout_ms = min(
            request.timeout_ms or managed.policy.max_timeout_ms,
            managed.policy.max_timeout_ms,
        )
        self._validate_network_request(managed, request.network)
        needs_approval = (
            managed.policy.approval_policy == AutomationApprovalPolicy.ALWAYS
        )
        if (
            managed.policy.approval_policy == AutomationApprovalPolicy.ON_BOUNDARY
            and request.network == AutomationNetworkMode.PROJECT_SCOPE
            and not managed.entity.network_granted
        ):
            needs_approval = True
        if managed.scope is not None and managed.scope.bypass_permissions:
            needs_approval = False
        if needs_approval:
            approval = await self._authorize_or_request(
                managed,
                request,
                approval=approval,
                requested_by=requested_by,
                owner_kind=owner_kind,
                owner_id=owner_id,
                tool_call_id=tool_call_id,
            )
        elif approval is not None:
            raise AutomationPolicyDenied(
                "an approval was supplied for an automatic command"
            )
        if (
            request.network == AutomationNetworkMode.PROJECT_SCOPE
            and not managed.entity.network_granted
        ):
            await managed.backend.enable_network()
            managed.entity = await self.store.update(
                AutomationSession,
                managed.entity.id,
                {"network_granted": True},
                expected_revision=managed.entity.revision,
            )
        process_id = str(uuid4())
        results_api_key = secrets.token_urlsafe(32) if request.background else None
        results_url = (
            f"{self.callback_origin}/api/v1/automation-processes/{process_id}/results"
            if request.background and self.callback_origin
            else None
        )
        execution = CommandExecution(
            id=self._execution_id(process_id),
            engagement_id=engagement_id,
            session_id=managed.entity.id,
            process_id=process_id,
            command=request.command,
            command_sha256=hashlib.sha256(request.command.encode()).hexdigest(),
            cwd=request.cwd,
            network=request.network,
            background=request.background,
            runtime_digest=managed.entity.runtime_digest,
            policy_revision=managed.policy.revision,
            scope_policy_revision=managed.scope.revision if managed.scope else None,
            metadata={
                "execution_mode": managed.policy.execution_mode,
                "owner_kind": owner_kind,
                "owner_id": owner_id,
                "tool_call_id": tool_call_id,
                "chat_session_id": chat_session_id,
                "chat_turn_id": chat_turn_id,
                "approval_id": approval.id if approval is not None else None,
                "timeout_ms": timeout_ms,
                **(
                    {
                        "results_url": results_url,
                        "results_key_sha256": hashlib.sha256(
                            results_api_key.encode("utf-8")
                        ).hexdigest(),
                    }
                    if results_url and results_api_key
                    else {}
                ),
            },
        )
        managed_host = isinstance(managed.backend, ManagedHostRuntimeSession)
        if managed_host:
            execution = execution.model_copy(
                update={"status": CommandExecutionStatus.QUEUED}
            )
        execution = await self.store.create(execution)
        if managed_host:
            execution = await self._admit_host_command(
                managed,
                execution,
                process_id,
                labels=host_command_labels(
                    command=request.command,
                    cwd=request.cwd,
                    owner_kind=owner_kind,
                    owner_id=owner_id,
                    tool_call_id=tool_call_id,
                    chat_session_id=chat_session_id,
                    chat_turn_id=chat_turn_id,
                    execution_id=execution.id,
                    process_id=process_id,
                    background=request.background,
                    # High-priority chats and projects are admitted first.
                    priority=(
                        "high"
                        if await is_high(self.store, engagement_id, chat_session_id)
                        else None
                    ),
                ),
            )
        extra_env = (
            {
                "NEBULA_RESULTS_URL": results_url,
                "NEBULA_RESULTS_KEY": results_api_key,
                "NEBULA_PROCESS_ID": process_id,
                **({"NEBULA_TOOL_CALL_ID": tool_call_id} if tool_call_id else {}),
            }
            if results_url and results_api_key
            else None
        )
        command = request.command
        if saved:
            # The stored command keeps its placeholders; the shell reads each
            # value from an environment variable only this process receives.
            command = to_environment_references(command)
            extra_env = {
                **(extra_env or {}),
                **{environment_name(name): value for name, value in saved.items()},
            }
        directory: Path | None = None
        try:
            # Before the start: a process without its output folder would run
            # with nothing to time it out or stop it.
            directory = create_capture_directory(self.capture_root, process_id)
            backend = await managed.backend.run(
                process_id, command, request.cwd, extra_env=extra_env
            )
        except BaseException as exc:
            stopped = isinstance(exc, asyncio.CancelledError)
            detail = "Stopped while the command was starting." if stopped else str(exc)

            async def record_unstarted() -> None:
                try:
                    await self.store.update(
                        CommandExecution,
                        execution.id,
                        {
                            "status": self._stop_status()
                            if stopped
                            else CommandExecutionStatus.FAILED,
                            "completed_at": utc_now(),
                            "error": detail[:4_000],
                        },
                        expected_revision=execution.revision,
                    )
                finally:
                    if directory is not None:
                        shutil.rmtree(directory, ignore_errors=True)
                    if isinstance(managed.backend, ManagedHostRuntimeSession):
                        await managed.backend.release(process_id)

            await finish_cleanup(record_unstarted())
            raise
        process = _ManagedProcess(
            execution=execution,
            backend=backend,
            stdout=_Capture(directory / "stdout"),
            stderr=_Capture(directory / "stderr"),
            capture_directory=directory,
            secrets=dict(saved),
        )
        process.drain_tasks = (
            create_diagnostic_task(
                process.stdout.drain(backend.stdout),
                feature="runtime",
                event_code="runtime.stdout_drain",
                failure_message="Command stdout capture stopped unexpectedly.",
            ),
            create_diagnostic_task(
                process.stderr.drain(backend.stderr),
                feature="runtime",
                event_code="runtime.stderr_drain",
                failure_message="Command stderr capture stopped unexpectedly.",
            ),
        )
        process.final_task = create_diagnostic_task(
            self._finalize_process(process),
            feature="runtime",
            event_code="runtime.process_finalize",
            failure_message="Command finalization stopped unexpectedly.",
        )
        managed.processes[process_id] = process
        self._processes[process_id] = process
        create_diagnostic_task(
            self._timeout_process(process, timeout_ms / 1_000),
            feature="runtime",
            event_code="runtime.process_timeout",
            failure_message="Command timeout supervision stopped unexpectedly.",
        )
        if request.background:
            return self._result(
                managed,
                process,
                stdout="",
                stderr="",
                results_url=results_url,
                results_api_key=results_api_key,
                tool_call_id=tool_call_id,
                chat_session_id=chat_session_id,
                chat_turn_id=chat_turn_id,
            )
        try:
            # Shielded: cancelling the caller must not cancel finalization,
            # which would leave the process running with no timeout either.
            await asyncio.shield(process.final_task)
        except asyncio.CancelledError:
            # The caller stopped waiting (an operator Stop, a turn that
            # ended, or Core stopping). A foreground command has no one left
            # to read its result, so it stops too.
            if not process.final_task.done():
                process.forced_status = self._stop_status()
                await asyncio.shield(process.backend.terminate())
            raise
        return await self._poll(managed, process, MAX_POLL_BYTES)

    async def _admit_host_command(
        self,
        managed: _ManagedSession,
        execution: CommandExecution,
        process_id: str,
        *,
        labels: dict[str, Any],
    ) -> CommandExecution:
        """Wait for a Core-wide Host command slot, then mark the command running.

        Queued time does not count against the command's timeout. A cancel or
        a stopped turn ends the wait and records why it never started.
        """
        backend = managed.backend
        assert isinstance(backend, ManagedHostRuntimeSession)
        try:
            await backend.admit(process_id, execution_id=execution.id, labels=labels)
        except BaseException as error:
            if isinstance(error, HostCommandCancelled):
                status, detail = CommandExecutionStatus.CANCELLED, str(error)
            elif isinstance(error, asyncio.CancelledError):
                status = self._stop_status()
                detail = (
                    "Stopped while waiting for a Host command slot; it never started."
                )
            else:
                status, detail = CommandExecutionStatus.FAILED, str(error)
            current = await self.store.get(CommandExecution, execution.id)
            await finish_cleanup(
                self.store.update(
                    CommandExecution,
                    execution.id,
                    {
                        "status": status,
                        "completed_at": utc_now(),
                        "error": detail[:4_000],
                    },
                    expected_revision=current.revision,
                )
            )
            if isinstance(error, (HostCommandCancelled, MemoryAdmissionTimeout)):
                raise AutomationRuntimeUnavailable(detail) from error
            raise
        try:
            return await self.store.update(
                CommandExecution,
                execution.id,
                {"status": CommandExecutionStatus.RUNNING, "started_at": utc_now()},
                expected_revision=execution.revision,
            )
        except BaseException:
            # diagnostic-expected: the caller receives the failure; the slot
            # of a command that never started is given back.
            await backend.release(process_id)
            raise

    async def accept_results(
        self,
        process_id: str,
        api_key: str,
        request: ProcessResultsRequest,
        *,
        key_sha256: str | None = None,
    ) -> CommandExecution:
        """Complete a background command from a LAN results webhook.

        The process's own finalization can save the record while results are
        accepted. A results post that loses that race is decided again on
        the newest record: results are recorded on a still-open process, and
        a process that has meanwhile ended is refused with its outcome, never
        with a raw revision conflict. The posted output is stored once.
        ``key_sha256`` is the digest of a key an API worker already read; the
        key itself does not travel to this worker.
        """

        posted: list[tuple[Literal["stdout", "output"], Artifact]] | None = None
        for attempt in range(1, REVISE_ATTEMPTS + 1):
            try:
                execution = await self.store.get(
                    CommandExecution, self._execution_id(process_id)
                )
            except NotFoundError:
                # diagnostic-expected: refused like a wrong key, so a caller
                # cannot learn which processes exist.
                raise AutomationPolicyDenied(INVALID_RESULTS_KEY) from None
            if posted is None and not results_key_matches(
                execution, key_sha256 or results_key_digest(api_key)
            ):
                raise AutomationPolicyDenied(INVALID_RESULTS_KEY)
            settled = await self._settled_results(execution, request)
            if settled is not None:
                return settled
            if posted is None:
                posted = self._callback_artifacts(execution, request)
            try:
                return await self._record_results(execution, request, posted)
            except RevisionConflict:
                # diagnostic-expected: decide again on the newest record; the
                # last loss reaches the caller.
                if attempt == REVISE_ATTEMPTS:
                    raise
        raise ConflictError("process kept changing while results were recorded")

    async def _settled_results(
        self, execution: CommandExecution, request: ProcessResultsRequest
    ) -> CommandExecution | None:
        """The record if these results are already saved; raise if it cannot take them."""

        if execution.metadata.get("results_received"):
            effective_exit = (
                request.exit_code
                if request.exit_code is not None
                else (0 if request.status == "complete" else 1)
            )
            recorded_status = (
                "complete"
                if execution.status == CommandExecutionStatus.COMPLETED
                else "failed"
            )
            if (
                recorded_status == request.status
                and execution.exit_code == effective_exit
                and execution.metadata.get("results_summary") == request.summary
                and await self._recorded_content(execution)
                == {
                    kind: hashlib.sha256(data).hexdigest()
                    for kind, data in request.posted_content().items()
                }
            ):
                return execution
            raise ConflictError(
                "different results were already recorded for this process"
            )
        if execution.status not in {
            CommandExecutionStatus.RUNNING,
            CommandExecutionStatus.INTERRUPTED,
        }:
            raise ConflictError(
                f"process cannot accept results from {execution.status.value}"
            )
        return None

    async def _recorded_content(self, execution: CommandExecution) -> dict[str, str]:
        """Digest of each posted part; the content itself lives in its artifact."""

        recorded: dict[str, str] = {}
        for kind in ("stdout", "output"):
            artifact_id = execution.metadata.get(f"results_{kind}_artifact_id")
            if not isinstance(artifact_id, str):
                continue
            try:
                recorded[kind] = (await self.store.get(Artifact, artifact_id)).sha256
            except NotFoundError:
                # diagnostic-expected: deleted evidence cannot confirm a retry
                # is identical, so it is refused as different.
                recorded[kind] = ""
        return recorded

    async def _record_results(
        self,
        execution: CommandExecution,
        request: ProcessResultsRequest,
        posted: list[tuple[Literal["stdout", "output"], Artifact]],
    ) -> CommandExecution:
        status = (
            CommandExecutionStatus.COMPLETED
            if request.status == "complete"
            else CommandExecutionStatus.FAILED
        )
        async with self.store.transaction() as transaction:
            # The posted output and the execution that points at it commit
            # together, so a receipt never names an artifact that is missing.
            (await transaction.add_all([artifact for _, artifact in posted]))
            return await transaction.update(
                CommandExecution,
                execution.id,
                {
                    "status": status,
                    "completed_at": utc_now(),
                    "exit_code": request.exit_code
                    if request.exit_code is not None
                    else (0 if request.status == "complete" else 1),
                    "error": None
                    if request.status == "complete"
                    else (request.summary or "callback reported failure"),
                    # The posted stdout and output live in their artifacts;
                    # the record keeps only what its receipt needs, so it
                    # stays small wherever it is listed.
                    "metadata": {
                        **execution.metadata,
                        "results_received": True,
                        "results_summary": request.summary,
                        **{
                            f"results_{kind}_artifact_id": artifact.id
                            for kind, artifact in posted
                        },
                    },
                },
                expected_revision=execution.revision,
            )

    def _callback_artifacts(
        self, execution: CommandExecution, request: ProcessResultsRequest
    ) -> list[tuple[Literal["stdout", "output"], Artifact]]:
        """Keep a callback's posted output as evidence the model reads on demand.

        Like captured process output it never enters model context whole: the
        receipt names these artifacts and ``tool_output`` returns bounded,
        redacted excerpts. They carry the command's tool call so the same
        ownership check authorizes them.
        """

        metadata = {
            "command_execution_id": execution.id,
            "process_id": execution.process_id,
            "tool_call_id": execution.metadata.get("tool_call_id"),
            "callback": True,
        }
        posted: list[tuple[Literal["stdout", "output"], Artifact]] = []
        content = request.posted_content()
        if "stdout" in content:
            data = content["stdout"]
            posted.append(
                (
                    "stdout",
                    self.artifact_store.put_bytes(
                        data,
                        engagement_id=execution.engagement_id,
                        filename=f"command-{execution.id}.results-stdout.txt",
                        media_type="text/plain",
                        source="automation-runtime-callback",
                        metadata={
                            **metadata,
                            "kind": "stdout",
                            "searchable": b"\x00" not in data[:8192],
                        },
                    ),
                )
            )
        if "output" in content:
            posted.append(
                (
                    "output",
                    self.artifact_store.put_bytes(
                        content["output"],
                        engagement_id=execution.engagement_id,
                        filename=f"command-{execution.id}.results-output.json",
                        media_type="application/json",
                        source="automation-runtime-callback",
                        metadata={**metadata, "kind": "parsed", "searchable": True},
                    ),
                )
            )
        return posted

    async def process_io(
        self,
        process_id: str,
        request: ProcessIORequest,
        *,
        engagement_id: str | None = None,
        owner_id: str | None = None,
    ) -> CommandResult:
        process = self._processes.get(process_id)
        if process is None:
            execution = await self.store.get(
                CommandExecution, self._execution_id(process_id)
            )
            if engagement_id is not None and execution.engagement_id != engagement_id:
                raise AutomationPolicyDenied("command process is unavailable")
            if owner_id is not None and execution.metadata.get("owner_id") != owner_id:
                raise AutomationPolicyDenied("command process is unavailable")
            session = await self.store.get(AutomationSession, execution.session_id)
            return CommandResult(
                session_id=session.id,
                process_id=process_id,
                execution_id=execution.id,
                status=execution.status,
                exit_code=execution.exit_code,
                stdout_artifact_id=execution.stdout_artifact_id,
                stderr_artifact_id=execution.stderr_artifact_id,
                redacted_stdout_artifact_id=execution.redacted_stdout_artifact_id,
                redacted_stderr_artifact_id=execution.redacted_stderr_artifact_id,
                workspace_changes=execution.workspace_changes,
                output_truncated=execution.stdout_truncated
                or execution.stderr_truncated,
                network_granted=session.network_granted,
            )
        managed = self._sessions.get(process.execution.session_id)
        if managed is None:
            raise AutomationRuntimeUnavailable("automation session is unavailable")
        if (
            engagement_id is not None
            and process.execution.engagement_id != engagement_id
        ):
            raise AutomationPolicyDenied("command process is unavailable")
        if (
            owner_id is not None
            and process.execution.metadata.get("owner_id") != owner_id
        ):
            raise AutomationPolicyDenied("command process is unavailable")
        if request.action == "write":
            assert request.input is not None
            saved = await saved_credentials_in(self.store, None, request.input)
            process.secrets.update(saved)
            data = substitute(request.input, saved).encode("utf-8")
            if len(data) > MAX_PROCESS_INPUT_BYTES:
                raise AutomationRuntimeError("process input exceeds 1048576 bytes")
            await process.backend.write(data)
        elif request.action == "terminate":
            process.forced_status = CommandExecutionStatus.CANCELLED
            await process.backend.terminate()
            if process.final_task is not None:
                # Shielded so a cancelled caller cannot cancel the finalizer
                # and leave the terminated command recorded as running.
                await asyncio.shield(process.final_task)
        return await self._poll(managed, process, request.max_bytes)

    async def list_processes(self, session_id: str) -> list[CommandExecution]:
        session = await self.store.get(AutomationSession, session_id)
        # Filtered in SQL within the session's project, oldest first, so the
        # read does not load every command Core has ever run.
        return await self.store.find_entities(
            CommandExecution,
            {"session_id": session_id},
            engagement_id=session.engagement_id,
        )

    async def native_hook_process_context(
        self,
        process_id: str,
        *,
        engagement_id: str,
        owner_id: str,
    ) -> dict[str, str] | None:
        """Return a same-owner process summary for a native tool hook."""

        try:
            execution = await self.store.get(
                CommandExecution, self._execution_id(process_id)
            )
        except NotFoundError:
            # diagnostic-expected: the normal process_io path reports this missing process.
            return None
        if (
            execution.engagement_id != engagement_id
            or execution.metadata.get("owner_id") != owner_id
        ):
            return None
        return {
            "command": execution.command,
            "cwd": execution.cwd,
            "status": execution.status.value,
        }

    async def close_session(self, session_id: str) -> AutomationSession:
        managed = self._sessions.get(session_id)
        if managed is None:
            return await self.store.get(AutomationSession, session_id)
        current_task = asyncio.current_task()
        if (
            managed.scope_expiry_task is not None
            and managed.scope_expiry_task is not current_task
        ):
            managed.scope_expiry_task.cancel()
        if managed.entity.status == AutomationSessionStatus.READY:
            managed.entity = await self.store.update(
                AutomationSession,
                session_id,
                {"status": AutomationSessionStatus.CLOSING},
                expected_revision=managed.entity.revision,
            )
        for process in list(managed.processes.values()):
            if process.final_task is not None and not process.final_task.done():
                process.forced_status = self._stop_status()
                await process.backend.terminate()
        await asyncio.gather(
            *(
                process.final_task
                for process in managed.processes.values()
                if process.final_task is not None
            ),
            return_exceptions=True,
        )
        await managed.backend.close()
        managed.entity = await self.store.get(AutomationSession, session_id)
        if managed.entity.status != AutomationSessionStatus.CLOSED:
            managed.entity = await self.store.update(
                AutomationSession,
                session_id,
                {
                    "status": AutomationSessionStatus.CLOSED,
                    "completed_at": utc_now(),
                },
                expected_revision=managed.entity.revision,
            )
        self._sessions.pop(session_id, None)
        self._owner_sessions.pop(
            (
                managed.entity.engagement_id,
                managed.entity.owner_kind,
                managed.entity.owner_id,
            ),
            None,
        )
        for process_id, process in managed.processes.items():
            self._processes.pop(process_id, None)
            self._discard_capture(process)
        return managed.entity

    @staticmethod
    def _host_session_idle(managed: _ManagedSession) -> bool:
        """Whether closing this Host session can end nothing still running.

        Idle means no command between lookup and registration, every tracked
        process finalized and, for a protected session, no command group still
        held (a detached descendant keeps its group and job until it exits).
        Docker sessions never count: their container keeps state and
        background processes outside the workspace that closing would lose.
        """
        backend = managed.backend
        if not isinstance(backend, HostRuntimeSession) or managed.active_uses:
            return False
        if managed.entity.status != AutomationSessionStatus.READY:
            return False
        if any(
            process.final_task is None or not process.final_task.done()
            for process in managed.processes.values()
        ):
            return False
        if isinstance(backend, ManagedHostRuntimeSession):
            return not backend.jobs and not backend._settling
        return all(
            process.process.returncode is not None for process in backend.processes
        )

    async def release_idle_sessions_for_handoff(self, engagement_id: str) -> list[str]:
        """Close this project's idle Host sessions at a handoff boundary.

        A Host session holds no state beyond its live commands: finished
        command results are durable, and the owner's next command opens a
        fresh session on whichever runtime then owns the project. Busy, held
        or Docker sessions stay open and keep pinning the project.
        """

        # Its steady writes would change the project under every checkpoint
        # scan. The next start of a worker for this project continues it.
        await self._stop_closing_observations()
        released: list[str] = []
        for session_id, managed in list(self._sessions.items()):
            if managed.entity.engagement_id != engagement_id:
                continue
            if not self._host_session_idle(managed):
                continue
            entity = managed.entity
            async with self._owner_lock(
                (entity.engagement_id, entity.owner_kind, entity.owner_id)
            ):
                # Re-checked under the owner lock, which session lookup takes.
                if self._sessions.get(
                    session_id
                ) is not managed or not self._host_session_idle(managed):
                    continue
                try:
                    await self.close_session(session_id)
                except Exception as caught_error:
                    # The session stays open and keeps pinning the project.
                    record_caught_exception(
                        "runtime",
                        "runtime.handoff_session_release_failed",
                        "An idle Host session could not be closed for handoff.",
                        caught_error,
                        stage="project-handoff",
                    )
                    continue
            released.append(session_id)
        return released

    def _host_backend_for(self, process: _ManagedProcess) -> HostRuntimeSession | None:
        managed = self._sessions.get(process.execution.session_id)
        if managed is not None and isinstance(managed.backend, HostRuntimeSession):
            return managed.backend
        return None

    def _leftover_owner(self, execution: CommandExecution) -> LeftoverOwner | None:
        """The turn whose end makes this command's leftover processes reapable."""

        turn_id = execution.metadata.get("chat_turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            return None

        async def ended() -> bool:
            try:
                turn = await self.store.get(ChatTurn, turn_id)
            except NotFoundError:
                # diagnostic-expected: a deleted turn has ended.
                return True
            return turn.status in _TURN_ENDED

        async def reaped(count: int | None) -> None:
            await self._record_leftovers_reaped(execution, turn_id, count)

        return LeftoverOwner(turn_id=turn_id, ended=ended, reaped=reaped)

    async def _record_leftovers_reaped(
        self, execution: CommandExecution, turn_id: str, count: int | None
    ) -> None:
        """Record on the command and its tool call that Core reaped leftovers."""

        note = {
            "reaped_count": count,
            "reaped_at": utc_now().isoformat(),
            "reason": "turn_ended",
            "chat_turn_id": turn_id,
        }
        record_diagnostic(
            "info",
            "runtime",
            "runtime.host_leftovers_reaped",
            "Core stopped processes a Host command left running after its turn ended.",
            project_id=execution.engagement_id,
            execution_id=execution.id,
            session_id=execution.session_id,
            stage="host-leftover",
            outcome="success",
            metadata={"entity_type": "chat_turn", "entity_id": turn_id, "count": count},
        )
        targets: list[tuple[type[Any], str | None]] = [
            (CommandExecution, execution.id),
            (ToolCall, execution.metadata.get("tool_call_id")),
        ]
        for kind, entity_id in targets:
            if not isinstance(entity_id, str):
                continue
            for attempt in range(1, REVISE_ATTEMPTS + 1):
                try:
                    current = await self.store.get(kind, entity_id)
                    await self.store.update(
                        kind,
                        entity_id,
                        {"metadata": {**current.metadata, "leftover_processes": note}},
                        expected_revision=current.revision,
                    )
                    break
                except NotFoundError:
                    # diagnostic-expected: the record was deleted with its chat.
                    break
                except RevisionConflict:
                    # diagnostic-expected: retry on the newest record.
                    if attempt == REVISE_ATTEMPTS:
                        raise

    def _owner_lock(self, key: tuple[str, str, str]) -> asyncio.Lock:
        lock = self._owner_locks.get(key)
        if lock is None:
            lock = self._owner_locks[key] = asyncio.Lock()
        return lock

    async def _expire_session_at_scope_boundary(
        self, session_id: str, expires_at: datetime
    ) -> None:
        delay = max(0.0, (expires_at - utc_now()).total_seconds())
        try:
            await asyncio.sleep(delay)
            if session_id in self._sessions:
                await self.close_session(session_id)
        except asyncio.CancelledError:
            # diagnostic-expected: session shutdown cancels the scope-expiry timer.
            return

    @staticmethod
    def _require_nothing_running(managed: _ManagedSession) -> None:
        running = [
            process.execution
            for process in managed.processes.values()
            if process.final_task is not None and not process.final_task.done()
        ]
        if running:
            named = "; ".join(
                f"{item.command[:120]!r} (process {item.process_id})"
                for item in running[:5]
            )
            raise AutomationRuntimeUnavailable(
                "This command session lost its network connection, and a new one "
                f"would end what still runs in it: {named}. Wait for it or "
                "terminate it, then run this command again."
            )

    async def _get_or_create_session(
        self,
        *,
        engagement_id: str,
        owner_kind: str,
        owner_id: str,
        chat_origin: bool = False,
        needs_network: bool = False,
    ) -> _ManagedSession:
        from .temporary_command_override import unmanaged_commands_allowed
        from .execution_policy import effective_scope

        async def require_host_command_access() -> Any:
            """Return the protected runner, or None for the operator override."""
            from .host_memory_client import HostMemoryRunner

            runner = HostMemoryRunner.from_environment()
            healthy, detail = await runner.available()
            if healthy:
                return runner
            if (
                owner_kind == "chat" or (owner_kind == "harness" and chat_origin)
            ) and unmanaged_commands_allowed(engagement_id):
                return None
            await self.memory_compute.reject_unsupported(
                "local",
                project_id=engagement_id,
                resource_kind="host_command_session",
                resource_id=owner_id,
                detail=detail,
            )

        key = (engagement_id, owner_kind, owner_id)
        async with self._owner_lock(key):
            existing_id = self._owner_sessions.get(key)
            if existing_id is not None and existing_id in self._sessions:
                existing = self._sessions[existing_id]
                current_policy = await self.project_policy(engagement_id)
                current_scope = await effective_scope(self.store, engagement_id)
                usable = (
                    existing.policy.revision == current_policy.revision
                    and _same_boundary(existing.scope, current_scope)
                    and not getattr(existing.backend, "ended", False)
                )
                lost = needs_network and getattr(
                    existing.backend, "network_lost", False
                )
                if usable and lost:
                    # Replacing the session would end these without a word.
                    self._require_nothing_running(existing)
                if usable and not lost:
                    existing.scope = current_scope
                    if existing.policy.execution_mode == "host" and not isinstance(
                        existing.backend, ManagedHostRuntimeSession
                    ):
                        await require_host_command_access()
                    return existing
                # Rebuild the execution boundary as well as its approval policy.
                await self.close_session(existing_id)
            engagement = await self.store.get(Engagement, engagement_id)
            policy = await self.project_policy(engagement_id)
            if policy.execution_mode == "host":
                host_runner = await require_host_command_access()
                if not policy.host_access_acknowledged:
                    raise AutomationPolicyDenied(
                        "Host access has not been acknowledged"
                    )
                workspace = (
                    (await resolve_workspace(self.workspace_resolver, engagement_id))
                    .expanduser()
                    .resolve(strict=True)
                )
                if not workspace.is_dir():
                    raise AutomationRuntimeUnavailable(
                        "project workspace is unavailable"
                    )
                scope = (
                    (await self.store.get(ScopePolicy, engagement.scope_policy_id))
                    if engagement.scope_policy_id
                    else None
                )
                scope = await effective_scope(self.store, engagement_id, scope)
                entity = AutomationSession(
                    engagement_id=engagement_id,
                    owner_kind=owner_kind,
                    owner_id=owner_id,
                    execution_mode="host",
                    runtime_image="host:/bin/bash",
                    runtime_digest=(await self.project_runtime_digest(engagement_id)),
                    runner_profile_id="host",
                    runner_profile_revision=1,
                    policy_id=policy.id,
                    policy_revision=policy.revision,
                    scope_policy_id=scope.id if scope else None,
                    scope_policy_revision=scope.revision if scope else None,
                    status=AutomationSessionStatus.READY,
                    network_granted=True,
                    metadata={
                        "network_boundary": "host_os",
                        "workspace": str(workspace),
                        "memory_runner": "nebula.memory-runner/v1"
                        if host_runner is not None
                        else "unmanaged_operator_override",
                    },
                )
                backend: RuntimeBackendSession
                if host_runner is None:
                    backend = HostRuntimeSession(workspace)
                else:
                    backend = ManagedHostRuntimeSession(
                        workspace, host_runner, self.memory_compute, engagement_id
                    )
                try:
                    async with self.store.transaction(immediate=True) as transaction:
                        (
                            await transaction.assert_project_workspace(
                                engagement_id, engagement.workspace_path
                            )
                        )
                        (await transaction.add(entity))
                except BaseException:
                    # diagnostic-expected: an unrecorded session releases its verified worker.
                    await finish_cleanup(backend.close())
                    raise
                managed = _ManagedSession(
                    entity=entity,
                    policy=policy,
                    scope=scope,
                    backend=backend,
                    workspace=workspace,
                )
                self._sessions[entity.id] = managed
                self._owner_sessions[key] = entity.id
                if (
                    scope is not None
                    and scope.not_after is not None
                    and not scope.bypass_permissions
                ):
                    managed.scope_expiry_task = create_diagnostic_task(
                        self._expire_session_at_scope_boundary(
                            entity.id, scope.not_after
                        ),
                        feature="runtime",
                        event_code="runtime.scope_expiry",
                        failure_message="Scope-expiry supervision stopped unexpectedly.",
                    )
                return managed
            async with self._session_lock:
                if self.cached_runtime_provider is not None:
                    # Another process may have rebuilt the shared image.
                    self._refresh_cached_runtime()
                profile = await self._select_runner(policy)
                if not self.runtime_image or not self.runtime_digest:
                    raise AutomationRuntimeUnavailable(
                        "prepare the existing Kali headless runtime before starting an agent session"
                    )
                if (
                    self._prepared_runner_profile_id is not None
                    and profile.id != self._prepared_runner_profile_id
                ):
                    raise AutomationRuntimeUnavailable(
                        "the selected runner does not own the prepared Kali runtime"
                    )
                if self.cached_runtime_provider is not None:
                    present, _ = await self._runner(profile).image_present(
                        self.runtime_image
                    )
                    if present is False:
                        raise AutomationRuntimeUnavailable(KALI_IMAGE_MISSING_DETAIL)
                workspace = (
                    (await resolve_workspace(self.workspace_resolver, engagement_id))
                    .expanduser()
                    .resolve(strict=True)
                )
                if not workspace.is_dir():
                    raise AutomationRuntimeUnavailable(
                        "project workspace is unavailable"
                    )
                scope = (
                    (await self.store.get(ScopePolicy, engagement.scope_policy_id))
                    if engagement.scope_policy_id is not None
                    else None
                )
                scope = await effective_scope(self.store, engagement_id, scope)
                rules, domains = self._network_boundary(policy, scope)
                vpn: VpnProfile | None = None
                vpn_config = None
                if policy.vpn_profile_id is not None:
                    if self.credential_store is None:
                        raise AutomationRuntimeUnavailable(
                            "VPN secret storage is unavailable"
                        )
                    vpn = await self.store.get(VpnProfile, policy.vpn_profile_id)
                    from .runtime_credential_access import resolve_credential_async

                    vpn_config = (
                        await resolve_credential_async(
                            self.credential_store,
                            vpn.secret_ref,
                            purpose="vpn",
                            profile_id=vpn.id,
                        )
                    ).get_secret_value()
                has_network_boundary = bool(rules or domains)
                session = AutomationSession(
                    engagement_id=engagement_id,
                    owner_kind=owner_kind,
                    owner_id=owner_id,
                    runtime_image=self.runtime_image,
                    runtime_digest=self.runtime_digest,
                    runner_profile_id=profile.id,
                    runner_profile_revision=profile.revision,
                    policy_id=policy.id,
                    policy_revision=policy.revision,
                    scope_policy_id=scope.id if scope is not None else None,
                    scope_policy_revision=scope.revision if scope is not None else None,
                    vpn_profile_id=vpn.id if vpn is not None else None,
                    vpn_profile_revision=vpn.revision if vpn is not None else None,
                    # Even an automatic project never receives egress until a
                    # command explicitly asks for project_scope.
                    network_granted=False,
                )
                async with self.store.transaction(immediate=True) as transaction:
                    (
                        await transaction.assert_project_workspace(
                            engagement_id, engagement.workspace_path
                        )
                    )
                    (await transaction.add(session))
                resolver_file: Path | None = None
                if domains:
                    resolver_directory = self.capture_root / session.id
                    resolver_directory.mkdir(mode=0o700)
                    resolver_file = resolver_directory / "resolv.conf"
                    resolver_file.write_text(
                        "nameserver 127.0.0.53\noptions attempts:1 timeout:2\n",
                        encoding="ascii",
                    )
                    # The file contains only the loopback resolver address and must
                    # be readable by the non-root process inside the container.
                    resolver_file.chmod(0o644)
                try:
                    backend = await self.session_factory(
                        SessionLaunch(
                            session_id=session.id,
                            project_id=engagement_id,
                            runner=self._runner(profile, workspace=workspace),
                            image=self.runtime_image,
                            workspace=workspace,
                            limits=SandboxLimits(
                                timeout_seconds=max(1, policy.max_timeout_ms // 1_000)
                            ),
                            egress_rules=tuple(rules),
                            egress_domains=tuple(domains),
                            egress_ports=tuple(scope.allowed_ports)
                            if scope is not None and domains
                            else (),
                            resolv_conf=resolver_file,
                            network_granted=session.network_granted,
                            vpn_config=vpn_config,
                            notebook_data_directory=(
                                (await self.notebook_data_directory(engagement_id))
                                if owner_kind == "notebook"
                                else None
                            ),
                        )
                    )
                except BaseException as exc:
                    # diagnostic-expected: a stopped start is recorded too, or
                    # the session would read as starting forever.
                    await finish_cleanup(
                        self.store.update(
                            AutomationSession,
                            session.id,
                            {
                                "status": AutomationSessionStatus.FAILED,
                                "completed_at": utc_now(),
                                "failure_detail": (
                                    str(exc)
                                    or "Stopped while the session was starting."
                                )[:4_000],
                            },
                            expected_revision=session.revision,
                        )
                    )
                    raise
                session = await self.store.update(
                    AutomationSession,
                    session.id,
                    {"status": AutomationSessionStatus.READY},
                    expected_revision=session.revision,
                )
                managed = _ManagedSession(
                    entity=session,
                    policy=policy,
                    scope=scope,
                    backend=backend,
                    workspace=workspace,
                )
                self._sessions[session.id] = managed
                self._owner_sessions[key] = session.id
                if (
                    scope is not None
                    and scope.not_after is not None
                    and not scope.bypass_permissions
                    and has_network_boundary
                ):
                    managed.scope_expiry_task = create_diagnostic_task(
                        self._expire_session_at_scope_boundary(
                            session.id, scope.not_after
                        ),
                        feature="runtime",
                        event_code="runtime.scope_expiry",
                        failure_message="Scope-expiry supervision stopped unexpectedly.",
                    )
                return managed

    async def _select_runner(
        self, policy: AutomationProjectPolicy
    ) -> StoredRunnerProfile:
        if policy.runner_profile_id is not None:
            profile = await self.store.get(
                StoredRunnerProfile, policy.runner_profile_id
            )
            if profile.enabled and profile.healthy:
                return profile
            raise AutomationRuntimeUnavailable(
                "selected runner is not verified healthy"
            )
        profiles = [
            item
            for item in (
                await self.store.list_entities(StoredRunnerProfile, limit=1_000)
            )
            if item.enabled and item.healthy
        ]
        if not profiles:
            raise AutomationRuntimeUnavailable(
                "no verified healthy container runner is configured"
            )
        return sorted(profiles, key=lambda item: (item.created_at, item.id))[0]

    def _runner(
        self,
        stored: StoredRunnerProfile,
        *,
        helper_image: str | None = None,
        workspace: Path | None = None,
    ) -> ContainerSandboxRunner:
        from .runner_profiles import container_runner_profile

        profile = container_runner_profile(stored)
        workspace_roots = [self.data_root]
        if workspace is not None:
            resolved_workspace = workspace.expanduser().resolve(strict=True)
            if not resolved_workspace.is_dir():
                raise AutomationRuntimeUnavailable(
                    "configured project workspace is not a directory"
                )
            if resolved_workspace not in workspace_roots:
                workspace_roots.append(resolved_workspace)
        return ContainerSandboxRunner(
            profile=profile,
            egress_controller=ContainerEgressController(
                helper_image=helper_image or self.runtime_image
            ),
            workspace_roots=workspace_roots,
            memory_compute=self.memory_compute,
            memory_profile_id=stored.id,
        )

    @staticmethod
    def _network_boundary(
        policy: AutomationProjectPolicy, scope: ScopePolicy | None
    ) -> tuple[list[EgressRule], list[str]]:
        if not policy.network_enabled or scope is None:
            return [], []
        if scope.allow_all_targets or scope.bypass_permissions:
            return [
                EgressRule(address="0.0.0.0/0", all_ports=True),
                EgressRule(address="::/0", all_ports=True),
            ], []
        ports = scope.allowed_ports
        rules = [
            EgressRule(address=value, ports=ports, all_ports=not ports)
            for value in scope.allowed_cidrs
        ]
        return _dedupe_rules(rules), list(scope.allowed_domains)

    @staticmethod
    def _validate_network_request(
        managed: _ManagedSession, network: AutomationNetworkMode
    ) -> None:
        if managed.policy.execution_mode == "host":
            if (
                managed.scope
                and not managed.scope.bypass_permissions
                and managed.scope.not_before
                and managed.scope.not_before > utc_now()
            ):
                raise AutomationPolicyDenied("project scope is not active yet")
            if (
                managed.scope
                and not managed.scope.bypass_permissions
                and managed.scope.not_after
                and managed.scope.not_after <= utc_now()
            ):
                raise AutomationPolicyDenied("project scope has expired")
            if network != AutomationNetworkMode.HOST:
                raise AutomationPolicyDenied(
                    "Host mode uses the host OS network boundary"
                )
            return
        if network == AutomationNetworkMode.HOST:
            raise AutomationPolicyDenied(
                "Host networking is unavailable in Docker mode"
            )
        if network == AutomationNetworkMode.NONE:
            return
        if not managed.policy.network_enabled:
            raise AutomationPolicyDenied(
                "project networking is disabled; use network 'none' for work that "
                "needs no network"
            )
        if managed.scope is None:
            raise AutomationPolicyDenied("project has no scope policy")
        if managed.scope.bypass_permissions:
            return
        if managed.scope.not_before and managed.scope.not_before > utc_now():
            raise AutomationPolicyDenied("project scope is not active yet")
        if managed.scope.not_after and managed.scope.not_after <= utc_now():
            raise AutomationPolicyDenied("project scope has expired")
        if (
            not managed.scope.allow_all_targets
            and not managed.scope.allowed_cidrs
            and not managed.scope.allowed_domains
        ):
            if managed.scope.allowed_urls:
                raise AutomationPolicyDenied(
                    "URL-only scope cannot authorize arbitrary shell networking"
                )
            raise AutomationPolicyDenied("project scope has no network destinations")
        if managed.backend.network_enabled:
            return

    async def _authorize_or_request(
        self,
        managed: _ManagedSession,
        request: RunCommandRequest,
        *,
        approval: Approval | None,
        requested_by: str,
        owner_kind: str,
        owner_id: str,
        tool_call_id: str | None,
    ) -> Approval:
        exact_request = {
            "tool_name": "run_command",
            "arguments": request.model_dump(mode="json"),
            "session_id": managed.entity.id,
            "runtime_digest": managed.entity.runtime_digest,
            "policy_revision": managed.policy.revision,
            "argument_editing": False,
        }
        if approval is None:
            created = Approval(
                engagement_id=managed.entity.engagement_id,
                run_id=owner_id,
                origin=(
                    ToolCallOrigin.CHAT
                    if owner_kind == "chat"
                    else ToolCallOrigin.MISSION
                ),
                chat_session_id=owner_id if owner_kind == "chat" else None,
                tool_call_id=tool_call_id,
                risk_class=RiskClass.WORKSPACE_WRITE,
                exact_request=exact_request,
                expected_effects=[
                    "Run a Bash command as the Core OS user with host filesystem and network access"
                    if managed.policy.execution_mode == "host"
                    else "Run an arbitrary Bash command in the project automation container"
                ],
                policy_rationale=(
                    "the project requires approval for every command"
                    if managed.policy.approval_policy == AutomationApprovalPolicy.ALWAYS
                    else "the command requests the project network boundary"
                ),
                requested_by=requested_by,
            )
            created = await self.store.create(created)
            raise CommandApprovalRequired(created)
        durable = await self.store.get(Approval, approval.id)
        if (
            durable.exact_request != exact_request
            or durable.engagement_id != managed.entity.engagement_id
        ):
            raise AutomationPolicyDenied("approval does not match this exact command")
        if durable.id in managed.used_approval_ids or (
            await self.store.has_entity_with_metadata(
                CommandExecution, "approval_id", durable.id
            )
        ):
            raise AutomationPolicyDenied("approval has already been consumed")
        if durable.status == ApprovalStatus.PENDING:
            raise CommandApprovalRequired(durable)
        if durable.status not in {ApprovalStatus.APPROVED, ApprovalStatus.EDITED}:
            raise AutomationPolicyDenied(f"approval was {durable.status.value}")
        if not durable.decided_by or durable.decided_at is None:
            raise AutomationPolicyDenied("approval is missing its operator decision")
        if durable.status == ApprovalStatus.EDITED:
            raise AutomationPolicyDenied(
                "command approvals cannot edit arbitrary shell text"
            )
        managed.used_approval_ids.add(durable.id)
        return durable

    async def _timeout_process(self, process: _ManagedProcess, seconds: float) -> None:
        if process.final_task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(process.final_task), timeout=seconds)
        except asyncio.TimeoutError:
            # diagnostic-expected: the supervised deadline deliberately terminalizes the process.
            process.forced_status = CommandExecutionStatus.TIMED_OUT
            await process.backend.terminate()

    async def _finalize_process(self, process: _ManagedProcess) -> CommandExecution:
        async with process.finalize_lock:
            exit_code = await process.backend.wait()
            if process.drain_tasks is not None:
                await self._settle_drains(process.drain_tasks)
            host = self._host_backend_for(process)
            if host is not None:
                if (
                    isinstance(host, ManagedHostRuntimeSession)
                    and process.forced_status is None
                    and await host.cancel_requested(process.execution.process_id)
                ):
                    process.forced_status = CommandExecutionStatus.CANCELLED
                host.settle_after_exit(
                    process.execution.process_id,
                    self._leftover_owner(process.execution),
                )
            status = process.forced_status or (
                CommandExecutionStatus.COMPLETED
                if exit_code == 0
                else CommandExecutionStatus.FAILED
            )
            metadata = {
                "command_execution_id": process.execution.id,
                "process_id": process.execution.process_id,
                "tool_call_id": process.execution.metadata.get("tool_call_id"),
            }
            stdout, redacted_stdout = await self._store_stream_artifacts(
                process.stdout.path,
                engagement_id=process.execution.engagement_id,
                filename=f"command-{process.execution.id}.stdout",
                kind="stdout",
                metadata=metadata,
                secrets=process.secrets,
            )
            stderr, redacted_stderr = await self._store_stream_artifacts(
                process.stderr.path,
                engagement_id=process.execution.engagement_id,
                filename=f"command-{process.execution.id}.stderr",
                kind="stderr",
                metadata=metadata,
                secrets=process.secrets,
            )
            # A results post can save the record while the process's own
            # output is stored. The outcome is then decided again on the
            # newest record, so the process's output joins the posted results
            # instead of finalization failing.
            for attempt in range(1, REVISE_ATTEMPTS + 1):
                try:
                    current = await self.store.get(
                        CommandExecution, process.execution.id
                    )
                    if current.metadata.get("results_received"):
                        # The callback already settled the outcome and woke the
                        # owner; the process's own output still joins the record so
                        # process_io and receipts find it as for any command.
                        process.execution = await self.store.update(
                            CommandExecution,
                            current.id,
                            {
                                "stdout_artifact_id": stdout.id,
                                "stderr_artifact_id": stderr.id,
                                "redacted_stdout_artifact_id": redacted_stdout.id,
                                "redacted_stderr_artifact_id": redacted_stderr.id,
                                "observed_stdout_bytes": process.stdout.observed,
                                "observed_stderr_bytes": process.stderr.observed,
                                "stdout_truncated": process.stdout.truncated,
                                "stderr_truncated": process.stderr.truncated,
                            },
                            expected_revision=current.revision,
                        )
                        return process.execution
                    process.execution = await self.store.update(
                        CommandExecution,
                        current.id,
                        {
                            "status": status,
                            "completed_at": utc_now(),
                            "exit_code": exit_code,
                            "stdout_artifact_id": stdout.id,
                            "stderr_artifact_id": stderr.id,
                            "redacted_stdout_artifact_id": redacted_stdout.id,
                            "redacted_stderr_artifact_id": redacted_stderr.id,
                            "observed_stdout_bytes": process.stdout.observed,
                            "observed_stderr_bytes": process.stderr.observed,
                            "stdout_truncated": process.stdout.truncated,
                            "stderr_truncated": process.stderr.truncated,
                            "error": (
                                "command timed out"
                                if status == CommandExecutionStatus.TIMED_OUT
                                else "command was cancelled"
                                if status == CommandExecutionStatus.CANCELLED
                                else "Core stopped before the process completed"
                                if status == CommandExecutionStatus.INTERRUPTED
                                else None
                            ),
                        },
                        expected_revision=current.revision,
                    )
                    break
                except RevisionConflict:
                    # diagnostic-expected: decide again on the newest record;
                    # the last loss reaches the caller.
                    if attempt == REVISE_ATTEMPTS:
                        raise
            if (
                process.execution.background
                and self.process_terminal_observer
                and status != CommandExecutionStatus.INTERRUPTED
            ):
                try:
                    # Awaited here, so the owner's resume runs (or its failure
                    # is recorded below) before finalization completes.
                    await call_async(
                        self.process_terminal_observer, process.execution.process_id
                    )
                except Exception as exc:
                    record_caught_exception(
                        "runtime",
                        "runtime.background_process_owner_notify_failed",
                        "A terminal background process could not notify its durable owner; reconciliation will retry.",
                        exc,
                        stage="process-finalize",
                    )
            return process.execution

    @staticmethod
    async def _settle_drains(
        drain_tasks: tuple[asyncio.Task[None], asyncio.Task[None]],
    ) -> None:
        try:
            await asyncio.wait_for(
                asyncio.gather(*drain_tasks), timeout=DRAIN_SETTLE_SECONDS
            )
        except asyncio.TimeoutError:
            # diagnostic-expected: a detached descendant kept a pipe open; stop capturing.
            for task in drain_tasks:
                task.cancel()
            await asyncio.gather(*drain_tasks, return_exceptions=True)

    async def _store_stream_artifacts(
        self,
        path: Path,
        *,
        engagement_id: str,
        filename: str,
        kind: str,
        metadata: dict[str, Any],
        secrets: dict[str, str] | None = None,
    ) -> tuple[Artifact, Artifact]:
        if secrets:
            # Even the "raw" artifact must not hold a saved password. The live
            # capture keeps its byte offsets; a scrubbed copy is stored.
            path = await asyncio.to_thread(_scrubbed_capture, path, secrets)
        # Up to MAX_CAPTURE_BYTES per stream: read and redact it once, off the
        # event loop, instead of three synchronous reads plus regex work on it.
        binary, visible = await asyncio.to_thread(_redacted_stream_copy, path)
        raw = self.artifact_store.put_file(
            path,
            engagement_id=engagement_id,
            filename=filename,
            media_type="application/octet-stream" if binary else "text/plain",
            source="automation-runtime",
            metadata={**metadata, "kind": kind, "searchable": not binary},
        )
        raw = await self.store.create(raw)
        if not binary and hashlib.sha256(visible).hexdigest() == raw.sha256:
            # Redaction found nothing to remove (almost every stream, and every
            # empty one): the captured bytes already are the redacted text, so
            # the redacted reference names them rather than a second row.
            return raw, raw
        redacted = self.artifact_store.put_bytes(
            visible,
            engagement_id=engagement_id,
            filename=f"{filename}.redacted.txt",
            media_type="text/plain",
            source="automation-runtime-redaction",
            parent_artifact_id=raw.id,
            metadata={**metadata, "kind": f"redacted_{kind}", "searchable": True},
        )
        redacted = await self.store.create(
            redacted.model_copy(update={"redacted": True})
        )
        return raw, redacted

    async def _poll(
        self, managed: _ManagedSession, process: _ManagedProcess, maximum: int
    ) -> CommandResult:
        await asyncio.sleep(0)
        ended = process.final_task is not None and process.final_task.done()
        stdout, process.stdout_offset = _read_increment(
            process.stdout.path,
            process.stdout_offset,
            maximum // 2,
            secrets=process.secrets,
            ended=ended,
        )
        stderr, process.stderr_offset = _read_increment(
            process.stderr.path,
            process.stderr_offset,
            maximum - len(stdout),
            secrets=process.secrets,
            ended=ended,
        )
        if process.final_task is not None and process.final_task.done():
            process.execution = await process.final_task
            if (
                process.stdout_offset >= process.stdout.retained
                and process.stderr_offset >= process.stderr.retained
            ):
                self._discard_capture(process)
        return self._result(
            managed,
            process,
            stdout=redact_text(
                scrub_bytes(stdout, process.secrets).decode("utf-8", errors="replace")
            ),
            stderr=redact_text(
                scrub_bytes(stderr, process.secrets).decode("utf-8", errors="replace")
            ),
        )

    @staticmethod
    def _result(
        managed: _ManagedSession,
        process: _ManagedProcess,
        *,
        stdout: str,
        stderr: str,
        results_url: str | None = None,
        results_api_key: str | None = None,
        tool_call_id: str | None = None,
        chat_session_id: str | None = None,
        chat_turn_id: str | None = None,
    ) -> CommandResult:
        execution = process.execution
        return CommandResult(
            session_id=managed.entity.id,
            process_id=execution.process_id,
            execution_id=execution.id,
            status=execution.status,
            exit_code=execution.exit_code,
            stdout=stdout,
            stderr=stderr,
            output_truncated=execution.stdout_truncated or execution.stderr_truncated,
            stdout_artifact_id=execution.stdout_artifact_id,
            stderr_artifact_id=execution.stderr_artifact_id,
            redacted_stdout_artifact_id=execution.redacted_stdout_artifact_id,
            redacted_stderr_artifact_id=execution.redacted_stderr_artifact_id,
            workspace_changes=execution.workspace_changes,
            network_granted=managed.entity.network_granted,
            results_url=results_url or execution.metadata.get("results_url"),
            results_api_key=results_api_key,
            tool_call_id=tool_call_id or execution.metadata.get("tool_call_id"),
            chat_session_id=chat_session_id
            or execution.metadata.get("chat_session_id"),
            chat_turn_id=chat_turn_id or execution.metadata.get("chat_turn_id"),
        )

    @staticmethod
    def _execution_id(process_id: str) -> str:
        return command_execution_id(process_id)


async def _communicate(
    process: asyncio.subprocess.Process, *, timeout: float
) -> tuple[bytes, bytes]:
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                # diagnostic-expected: the child exited between the returncode check and signal.
                pass
        await process.wait()
        raise AutomationRuntimeUnavailable("container runtime operation timed out")
    return (stdout or b"")[:2_000_000], (stderr or b"")[:2_000_000]


def _dedupe_rules(rules: list[EgressRule]) -> list[EgressRule]:
    output: list[EgressRule] = []
    seen: set[str] = set()
    for rule in rules:
        key = rule.model_dump_json()
        if key not in seen:
            seen.add(key)
            output.append(rule)
    return output


def _scrubbed_capture(path: Path, secrets: dict[str, str]) -> Path:
    """A copy of a captured stream with each saved password put back."""

    copy = path.with_name(path.name + ".scrubbed")
    copy.write_bytes(scrub_bytes(path.read_bytes() if path.is_file() else b"", secrets))
    return copy


def _redacted_stream_copy(path: Path) -> tuple[bool, bytes]:
    """Read a captured stream once: NUL-sniff its head and redact the text."""

    data = path.read_bytes()
    binary = b"\x00" in data[:8_192]
    return binary, redact_text(data.decode("utf-8", errors="replace")).encode()


def _read_increment(
    path: Path,
    offset: int,
    maximum: int,
    *,
    secrets: dict[str, str],
    ended: bool,
) -> tuple[bytes, int]:
    """The next part of a captured stream, never cut inside a secret.

    Each part is redacted on its own, so a secret split over two parts would
    show both halves. A possible first half waits for the next part.
    """

    if maximum <= 0 or not path.exists():
        return b"", offset
    with path.open("rb") as stream:
        # A part that is held back whole is read once more with room to finish.
        for limit in (maximum, maximum + 2 * SECRET_TAIL_BYTES):
            stream.seek(offset)
            data = stream.read(limit)
            more = bool(stream.read(1))
            held = 0
            if more or not ended:
                held = held_secret_bytes(data, secrets)
            if more:
                held = max(held, held_token_bytes(data))
            if held < len(data) or not more:
                break
        else:
            held = 0
    data = data[: len(data) - held]
    return data, offset + len(data)


__all__ = [
    "AutomationPolicyDenied",
    "AutomationRuntimeError",
    "AutomationRuntimeInfo",
    "AutomationRuntimeManager",
    "AutomationRuntimeUnavailable",
    "CommandApprovalRequired",
    "CommandResult",
    "ContainerRuntimeSession",
    "ProcessIORequest",
    "RunCommandRequest",
    "RuntimeBackendProcess",
    "RuntimeBackendSession",
    "SessionLaunch",
]
