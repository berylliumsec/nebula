"""Core's client for the protected memory runner on an SSH host.

An SSH host runs the same root ``nebula.memory-runner/v1`` service as a Linux
Core host (:mod:`nebula.v3.host_memory_runner`, unit
``nebula-memory-runner@<login user>``). Core reaches it through the system
``ssh`` client: each operation runs the runner module's unprivileged
``client`` mode as the SSH login user, which talks to the local runner socket.
A command therefore starts inside a kernel-enforced memory group on that host,
and its reservation is released only after the runner removed the group and
the kernel reported it empty.

A macOS host has no cgroups. It runs :mod:`nebula.v3.mac_memory_watchdog`
instead: a best-effort watchdog, installed in the login user's
``~/Library/Application Support/Nebula/memory-runner``, that speaks the same
client protocol, samples the command's process tree and kills it above the
limit. Its ``info`` reports ``enforcement: "watchdog"`` and
``kernel_enforced: false``, and Core labels it that way.

Every operation is a separate SSH channel over one shared connection that
Core starts per host (``ControlMaster``), so an operation costs one channel,
not one login.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import tempfile
from pathlib import Path
from typing import Any

from . import ssh_environments as ssh
from .diagnostics import record_caught_exception
from .host_memory_client import HostRunnerError, _result
from .memory_policy import MemoryLimits, MemoryRunnerCapabilities

SSH_RUNNER_PROFILE_PREFIX = "ssh-memory-runner:"
REMOTE_RUNNER_PATH = "/usr/lib/nebula/memory-runner/host_memory_runner.py"
# Under the login user's home on a macOS host; no root is involved.
MAC_RUNNER_DIRECTORY = "Library/Application Support/Nebula/memory-runner"
MAC_RUNNER_NAME = "mac_memory_watchdog.py"
REQUEST_TIMEOUT_SECONDS = 30
MAX_STREAM_BYTES = 1_000_000
# Must match ``host_memory_runner.CLIENT_MARKER`` / ``CLIENT_REFUSED``. The
# runner module is stdlib-only and is not imported into Core's process here.
CLIENT_MARKER = "nebula-memory-runner-refused:"
CLIENT_REFUSED = 125
STOP_GRACE_SECONDS = 5
CONTROL_PERSIST_SECONDS = 120


def ssh_runner_profile_id(alias: str) -> str:
    return SSH_RUNNER_PROFILE_PREFIX + alias


def alias_for_profile(profile_id: str | None) -> str | None:
    if profile_id and profile_id.startswith(SSH_RUNNER_PROFILE_PREFIX):
        return profile_id[len(SSH_RUNNER_PROFILE_PREFIX) :] or None
    return None


REMOTE_UNIT_PATH = "/etc/systemd/system/nebula-memory-runner@.service"
INSTALL_TIMEOUT_SECONDS = 120
# The systemd unit shipped as packaging/linux/nebula-memory-runner@.service.
# Hosts that are not running the Nebula package get this copy.
RUNNER_UNIT = """\
# Protected memory runner (nebula.memory-runner/v1) for Nebula Host commands.
#
# One instance per Core OS user. Enable for the account that runs Nebula Core:
#   sudo systemctl enable --now nebula-memory-runner@$USER
#
# The runner owns this unit's delegated cgroup-v2 subtree and starts each Host
# command as that user inside a root-owned memory group. Stopping the unit kills
# every job group; Core keeps their reservations charged until it verifies the
# groups are gone.
[Unit]
Description=Nebula protected memory runner for %i
Documentation=file:///usr/share/doc/nebula/MEMORY_BUDGETS.md
After=local-fs.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -I /usr/lib/nebula/memory-runner/host_memory_runner.py --client-user %i --socket /run/nebula-memory-runner/%i.sock --state-dir /var/lib/nebula-memory-runner/%i
Delegate=memory pids
KillMode=control-group
Restart=on-failure
RestartSec=2
UMask=0022
# No filesystem sandboxing here: jobs inherit this unit's mount namespace and
# Host commands need the Core user's normal filesystem access.

[Install]
WantedBy=multi-user.target
"""


def _mac_runner() -> str:
    return f"\"$HOME\"/'{MAC_RUNNER_DIRECTORY}/{MAC_RUNNER_NAME}'"


def unavailable_detail(alias: str, reason: str = "") -> str:
    detail = (
        f"SSH host {alias} has no running Nebula memory runner, so its commands "
        "are held: raw SSH cannot limit their memory or verify that every "
        "process they start is cleaned up. Use Install memory runner on this "
        "host in Settings › SSH environments."
    )
    return f"{detail} ({reason})" if reason else detail


def outdated_detail(alias: str) -> str:
    return (
        f"SSH host {alias} has a Nebula memory runner from before SSH command "
        "support, so its commands are held. The runner may still be serving "
        "local commands there. Use Install memory runner on this host in "
        "Settings › SSH environments to update it; that restarts the runner "
        "and ends commands it is running."
    )


def install_script() -> str:
    """A ``/bin/sh`` script that installs and starts the runner for the login user.

    Every privileged step uses ``sudo -n``, so a host whose sudo needs a
    password fails at once with exit status 4 instead of prompting.
    """

    import base64
    import shlex

    runner = (Path(__file__).with_name("host_memory_runner.py")).read_bytes()
    encoded_runner = base64.b64encode(runner).decode("ascii")
    encoded_unit = base64.b64encode(RUNNER_UNIT.encode()).decode("ascii")
    watchdog = Path(__file__).with_name(MAC_RUNNER_NAME).read_bytes()
    encoded_watchdog = base64.b64encode(watchdog).decode("ascii")
    return f"""set -eu
if [ "$(uname -s)" = Darwin ]; then
  # The macOS watchdog runs as the login user from its home; no sudo.
  if ! xcode-select -p >/dev/null 2>&1 || ! /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
    echo "This Mac has no Command Line Tools Python 3." >&2; exit 6
  fi
  directory="$HOME/{MAC_RUNNER_DIRECTORY}"
  mkdir -p "$directory"
  chmod 700 "$directory"
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  echo {shlex.quote(encoded_watchdog)} | base64 -d > "$work/watchdog.py"
  if ! cmp -s "$work/watchdog.py" "$directory/{MAC_RUNNER_NAME}"; then
    install -m 0600 "$work/watchdog.py" "$directory/{MAC_RUNNER_NAME}"
    # A supervisor without jobs restarts on the new code at its next use;
    # one with jobs keeps them and is replaced once it goes idle.
    pid=$(cat "$directory/state/daemon.pid" 2>/dev/null || true)
    if [ -n "$pid" ] && ! ls "$directory/state/jobs/"*.json >/dev/null 2>&1 \\
      && ps -p "$pid" -o command= 2>/dev/null | grep -q "{MAC_RUNNER_NAME} serve"; then
      kill "$pid" 2>/dev/null || true
      sleep 0.5
    fi
  fi
  reply=$(echo '{{"op":"info"}}' | /usr/bin/python3 -I "$directory/{MAC_RUNNER_NAME}" client 2>&1 | tail -n 1)
  case "$reply" in *'"ok":true'*) exit 0 ;; esac
  echo "$reply" >&2
  exit 5
fi
[ "$(uname -s)" = Linux ] || {{ echo "Only Linux and macOS hosts can run the memory runner." >&2; exit 3; }}
sudo -n true 2>/dev/null || {{ echo "sudo on this host needs a password." >&2; exit 4; }}
user=$(id -un)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
echo {shlex.quote(encoded_runner)} | base64 -d > "$work/runner.py"
echo {shlex.quote(encoded_unit)} | base64 -d > "$work/unit"
unit="nebula-memory-runner@$user"
# Restarting a running runner ends its commands, so only a changed install or
# a stopped runner restarts it.
changed=0
cmp -s "$work/runner.py" {REMOTE_RUNNER_PATH} 2>/dev/null || changed=1
cmp -s "$work/unit" {REMOTE_UNIT_PATH} 2>/dev/null || changed=1
if [ "$changed" = 1 ]; then
  sudo -n install -D -o root -g root -m 0644 "$work/runner.py" {REMOTE_RUNNER_PATH}
  sudo -n install -D -o root -g root -m 0644 "$work/unit" {REMOTE_UNIT_PATH}
  sudo -n systemctl daemon-reload
fi
sudo -n systemctl enable "$unit" >/dev/null 2>&1
if [ "$changed" = 1 ] || ! systemctl is-active --quiet "$unit"; then
  sudo -n systemctl restart "$unit"
fi
for _ in 1 2 3 4 5 6 7 8 9 10; do
  [ -S "/run/nebula-memory-runner/$user.sock" ] && systemctl is-active --quiet "$unit" && exit 0
  sleep 0.5
done
sudo -n journalctl -u "$unit" -n 5 --no-pager -o cat >&2 || true
exit 5
"""


def manual_install_commands() -> list[str]:
    """What an operator runs on the host when Core cannot use sudo there."""

    return [
        "sudo install -D -m 0644 host_memory_runner.py " + REMOTE_RUNNER_PATH,
        "sudo install -D -m 0644 nebula-memory-runner@.service " + REMOTE_UNIT_PATH,
        "sudo systemctl daemon-reload",
        'sudo systemctl enable --now "nebula-memory-runner@$(id -un)"',
    ]


async def install_runner(
    alias: str, *, config_path: Path | str | None = None
) -> tuple[bool, str]:
    """Install and start the runner on ``alias``. Returns ``(installed, detail)``."""

    # Read the bundled runner files before connecting, so a Core build that
    # lacks them reports it instead of leaving the request unconfirmed.
    try:
        script = install_script()
    except OSError as error:
        record_caught_exception(
            "runtime",
            "runtime.ssh_memory_runner.bundle_missing",
            "This Core build does not include the memory runner files.",
            error,
            stage="install",
            operation_failed=True,
        )
        return False, (
            "This Nebula Core build does not include the memory runner files, "
            f"so nothing was installed on {alias}. Update Core, then choose "
            "Install memory runner again."
        )
    argv = ssh.remote_command_argv(alias, "exec /bin/sh -s", path=config_path)
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _stdout, stderr = await asyncio.wait_for(
            process.communicate(script.encode()),
            timeout=INSTALL_TIMEOUT_SECONDS,
        )
    except BaseException:
        await _stop(process)
        raise
    text = stderr.decode("utf-8", errors="replace").strip()
    if process.returncode == 0:
        return True, f"The memory runner is running on {alias}."
    if process.returncode == 255:
        return False, (
            f"Could not connect to {alias} "
            f"({ssh.classify_ssh_failure(text)}): {text[-300:]}"
        )
    if process.returncode == 3:
        return False, f"{alias} is neither Linux nor macOS; its commands stay held."
    if process.returncode == 6:
        return False, (
            f"{alias} has no Command Line Tools Python 3, which the macOS memory "
            "watchdog needs. On the Mac, run xcode-select --install (or install "
            "Xcode), accept the dialog, then choose Install memory runner again."
        )
    if process.returncode == 4:
        return False, (
            f"sudo on {alias} needs a password, so Nebula cannot install the "
            "runner itself. Copy host_memory_runner.py and "
            "nebula-memory-runner@.service from a Nebula install to the host, "
            "then run: " + "; ".join(manual_install_commands())
        )
    return False, (
        f"The memory runner did not start on {alias}"
        + (f": {text[-600:]}" if text else ".")
    )


def _control_directory() -> Path:
    # Socket paths are limited to about 100 bytes, so this stays short.
    directory = Path(tempfile.gettempdir()) / f"nebula-ssh-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.stat().st_uid != os.getuid():
        raise HostRunnerError(
            "unavailable", f"{directory} belongs to another user; remove it"
        )
    os.chmod(directory, 0o700)
    return directory


def _options(master: str = "no") -> tuple[str, ...]:
    return (
        f"ControlMaster={master}",
        f"ControlPath={_control_directory()}/%C",
        f"ControlPersist={CONTROL_PERSIST_SECONDS}",
        "ServerAliveInterval=15",
        "ServerAliveCountMax=4",
    )


# One shared connection per SSH host. It is started on its own, with every
# descriptor on /dev/null: a master that ``ControlMaster=auto`` forks from an
# operation keeps that operation's output pipe open, so its reader never ends.
_masters: dict[tuple[int, str], asyncio.Lock] = {}


async def _ensure_master(alias: str, config_path: Path | str | None) -> None:
    lock = _masters.setdefault((id(asyncio.get_running_loop()), alias), asyncio.Lock())
    async with lock:
        check = await asyncio.create_subprocess_exec(
            *ssh._base_command(config_path),
            *[part for option in _options() for part in ("-o", option)],
            "-O",
            "check",
            "--",
            alias,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if await check.wait() == 0:
            return
        # ``-f`` returns once the connection is authenticated. A failure here
        # is not fatal: each operation then connects on its own and reports
        # the connection error itself.
        master = await asyncio.create_subprocess_exec(
            *ssh._base_command(config_path),
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={ssh.CONNECT_TIMEOUT_SECONDS}",
            *[part for option in _options("yes") for part in ("-o", option)],
            "-f",
            "-N",
            "--",
            alias,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            await asyncio.wait_for(
                master.wait(), timeout=ssh.CONNECT_TIMEOUT_SECONDS + 5
            )
        except asyncio.TimeoutError:  # diagnostic-expected: operations connect directly
            await _stop(master)


def _client_command(
    socket_path: str | None = None, runner_path: str | None = None
) -> str:
    """The remote ``/bin/sh`` command that runs the runner's client mode.

    Without an explicit ``runner_path`` the host picks its own runner: the
    root cgroup runner on Linux, the user's watchdog on macOS.
    """

    import shlex

    suffix = " client" + (
        f" --socket {shlex.quote(socket_path)}" if socket_path else ""
    )
    if runner_path is not None:
        return f"exec /usr/bin/python3 -I {shlex.quote(runner_path)}{suffix}"
    return (
        f"runner={shlex.quote(REMOTE_RUNNER_PATH)}; "
        f'[ "$(uname -s)" = Darwin ] && runner={_mac_runner()}; '
        f'exec /usr/bin/python3 -I "$runner"{suffix}'
    )


def refusal(stderr: str) -> tuple[str, str] | None:
    """The runner client's refusal line, as ``(code, detail)``."""

    for line in reversed(stderr.splitlines()):
        if line.startswith(CLIENT_MARKER):
            code, _, detail = line[len(CLIENT_MARKER) :].strip().partition(": ")
            return code or "failed", detail
    return None


async def _stop(process: asyncio.subprocess.Process) -> None:
    for signum in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:  # diagnostic-expected: ssh already exited
            break
        try:
            await asyncio.wait_for(process.wait(), timeout=STOP_GRACE_SECONDS)
        except asyncio.TimeoutError:  # diagnostic-expected: escalates to SIGKILL
            continue
        break
    await process.wait()


class SshMemoryRunner:
    """The protected runner on one SSH host, reached through the system client."""

    profile = None
    # A remote read is one SSH channel; usage is sampled less often than on Core.
    sample_seconds = 5.0

    def __init__(
        self,
        alias: str,
        *,
        config_path: Path | str | None = None,
        socket_path: str | None = None,
        runner_path: str | None = None,
    ):
        ssh._validate_alias(alias)
        self.alias = alias
        self.config_path = config_path
        self.socket_path = socket_path
        self.runner_path = runner_path
        self.memory_profile_id = ssh_runner_profile_id(alias)

    # -- identity used by launch ownership and recovery -------------------
    def memory_fingerprint(self) -> str:
        return hashlib.sha256(
            json.dumps(
                {"kind": "nebula.memory-runner/v1:ssh", "alias": self.alias},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    async def memory_identity(self) -> str:
        authority = (await self.info()).get("authority")
        if not isinstance(authority, str) or not 8 <= len(authority) <= 300:
            raise HostRunnerError(
                "unavailable", "the SSH host's memory runner reported no authority"
            )
        return "ssh:" + authority

    # -- transport ----------------------------------------------------------
    async def _argv(self, *, shared: bool = True) -> list[str]:
        if shared:
            await _ensure_master(self.alias, self.config_path)
        return ssh.remote_command_argv(
            self.alias,
            _client_command(self.socket_path, self.runner_path),
            path=self.config_path,
            # A command gets its own connection: a shared master holds the
            # output pipes, so stopping the local ssh would not end them.
            options=_options()
            if shared
            else ("ControlMaster=no", "ControlPath=none", "ServerAliveInterval=15"),
        )

    async def _request(self, operation: str, **fields: Any) -> dict[str, Any]:
        request = json.dumps({"op": operation, **fields}, separators=(",", ":"))
        try:
            process = await asyncio.create_subprocess_exec(
                *(await self._argv()),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            raise HostRunnerError(
                "unavailable", unavailable_detail(self.alias, str(error))
            ) from error
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(request.encode() + b"\n"),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except BaseException:
            await _stop(process)
            raise
        error_text = stderr.decode("utf-8", errors="replace")
        if process.returncode == 255:
            raise HostRunnerError(
                "unavailable",
                f"SSH connection to {self.alias} failed "
                f"({ssh.classify_ssh_failure(error_text)}): "
                f"{error_text.strip()[-500:]}",
            )
        refused = refusal(error_text)
        if refused is not None:
            raise HostRunnerError(*refused)
        lines = [line for line in stdout.splitlines() if line.strip()]
        if process.returncode != 0 and ssh.is_outdated_runner_output(error_text):
            raise HostRunnerError("unavailable", outdated_detail(self.alias))
        if process.returncode != 0 or not lines:
            raise HostRunnerError(
                "unavailable",
                unavailable_detail(
                    self.alias, error_text.strip()[-500:] or "no runner reply"
                ),
            )
        try:
            return _result(lines[-1])
        except HostRunnerError as error:
            if error.code == "unavailable":
                raise HostRunnerError(
                    "unavailable", unavailable_detail(self.alias, str(error))
                ) from error
            raise

    async def info(self) -> dict[str, Any]:
        document = await self._request("info")
        if document.get("protocol") != "nebula.memory-runner/v1":
            raise HostRunnerError("unsupported", "the SSH runner protocol differs")
        return document

    async def available(self) -> tuple[bool, str]:
        try:
            await self.info()
        except HostRunnerError as error:
            # diagnostic-expected: a missing runner keeps SSH commands held.
            return False, str(error)
        return True, f"Protected memory runner on {self.alias} is available."

    async def capabilities(self) -> MemoryRunnerCapabilities:
        try:
            document = await self.info()
        except HostRunnerError as error:
            # diagnostic-expected: capabilities report unsupported instead of failing.
            return MemoryRunnerCapabilities(
                environment="ssh",
                profile_id=self.memory_profile_id,
                detail=str(error),
            )
        capacity = document.get("capacity_bytes")
        if document.get("kernel_enforced") is not True and (
            document.get("enforcement") == "watchdog"
            and document.get("tracked_process_tree") is True
        ):
            return MemoryRunnerCapabilities(
                environment="ssh",
                profile_id=self.memory_profile_id,
                enforcement="watchdog",
                explicit_swap=document.get("explicit_swap") is True,
                live_update=document.get("live_update") is True,
                capacity_bytes=capacity
                if type(capacity) is int and capacity >= 16 * 1024 * 1024
                else None,
                detail=f"Commands on {self.alias} run under a watchdog limit: a "
                "best-effort supervisor samples the memory of the command's "
                "process tree a few times a second and kills the whole tree "
                "above the limit. This is not kernel containment.",
            )
        enforced = (
            document.get("kernel_enforced") is True
            and document.get("protected_process_tree") is True
        )
        return MemoryRunnerCapabilities(
            environment="ssh",
            profile_id=self.memory_profile_id,
            kernel_enforced=enforced,
            protected_process_tree=enforced,
            explicit_swap=document.get("explicit_swap") is True,
            pressure_threshold=document.get("pressure_threshold") is True,
            live_update=document.get("live_update") is True,
            capacity_bytes=capacity
            if type(capacity) is int and capacity >= 16 * 1024 * 1024
            else None,
            detail=f"Commands on {self.alias} run as its SSH login user inside a "
            "root-owned cgroup-v2 group with verified memory limits; every "
            "process they start is removed before the reservation is released."
            if enforced
            else unavailable_detail(self.alias),
            enforcement="kernel" if enforced else None,
        )

    # -- group lifecycle ------------------------------------------------------
    async def create(self, job_id: str, limits: MemoryLimits) -> dict[str, Any]:
        return await self._request(
            "create",
            job_id=job_id,
            max_bytes=limits.max_bytes,
            swap_bytes=limits.swap_bytes,
            high_bytes=limits.high_bytes,
        )

    async def observe(self, job_id: str) -> dict[str, Any] | None:
        report = await self._request("observe", job_id=job_id)
        return None if report.get("absent") else report

    async def update(self, job_id: str, limits: MemoryLimits) -> dict[str, Any]:
        return await self._request(
            "update",
            job_id=job_id,
            max_bytes=limits.max_bytes,
            swap_bytes=limits.swap_bytes,
            high_bytes=limits.high_bytes,
        )

    async def remove(self, job_id: str) -> dict[str, Any]:
        report = await self._request("remove", job_id=job_id)
        if report.get("group_empty") is not True:
            raise HostRunnerError(
                "unverified", "the SSH host's runner did not verify an empty group"
            )
        return report

    async def run(
        self, job_id: str, command: str, *, timeout_seconds: int
    ) -> tuple[int | None, bytes, bytes, bool]:
        """Run ``command`` (``/bin/sh -c``) in the job's group.

        Returns ``(exit_code, stdout, stderr, timed_out)``. On timeout or
        cancellation only the local ``ssh`` is stopped; the caller removes the
        group, which ends every process the command started.
        """

        request = json.dumps(
            {"op": "spawn", "job_id": job_id, "command": command},
            separators=(",", ":"),
        )
        process = await asyncio.create_subprocess_exec(
            *(await self._argv(shared=False)),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        assert process.stdin is not None
        process.stdin.write(request.encode() + b"\n")
        process.stdin.close()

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
            await _stop(process)
        except asyncio.CancelledError:  # diagnostic-expected: a stopped turn
            await _stop(process)
            readers.cancel()
            raise
        try:
            # Once ssh has exited, its output ends; never wait on a pipe some
            # other process still holds.
            stdout, stderr = await asyncio.wait_for(readers, STOP_GRACE_SECONDS)
        except asyncio.TimeoutError:  # diagnostic-expected: output already read is kept
            stdout = stderr = b""
        text = stderr.decode("utf-8", errors="replace")
        if process.returncode == 255 and not timed_out:
            raise HostRunnerError(
                "unavailable",
                f"SSH connection to {self.alias} failed "
                f"({ssh.classify_ssh_failure(text)}): {text.strip()[-500:]}",
            )
        if process.returncode == CLIENT_REFUSED and (found := refusal(text)):
            raise HostRunnerError(*found)
        return (None if timed_out else process.returncode), stdout, stderr, timed_out


def cleanup_runner_for_profile(
    profile_id: str | None, *, config_path: Path | str | None = None
) -> SshMemoryRunner | None:
    """The SSH runner that owns jobs of ``profile_id``, for recovery."""

    alias = alias_for_profile(profile_id)
    return None if alias is None else SshMemoryRunner(alias, config_path=config_path)
