"""Discover and reach SSH environments listed in the Core host's ``~/.ssh/config``.

Operators already describe their research machines in ``~/.ssh/config``. This
module turns that file into a list of candidate environments without taking
ownership of it:

* the file is only read, never written; wildcard ``Host`` patterns and
  ``Match`` blocks are reported as skipped rather than listed;
* resolved connection facts come from ``ssh -G``, so the values shown are the
  ones the system client will actually use (``Include``, defaults, canonical
  names);
* connections always go through the system ``ssh`` binary with ``BatchMode``,
  so ControlMaster, ProxyJump, agents, and ``known_hosts`` keep working and no
  interactive prompt can hang Core. Private key contents are never read.
"""

from __future__ import annotations

import glob
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

DEFAULT_CONFIG_PATH = Path("~/.ssh/config")
MAX_INCLUDE_DEPTH = 16
MAX_CONFIG_BYTES = 1_000_000
RESOLVE_TIMEOUT_SECONDS = 5.0
PROBE_TIMEOUT_SECONDS = 20.0
CONNECT_TIMEOUT_SECONDS = 10

_WILDCARD = re.compile(r"[*?!]")
_KEYWORD = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]*)\s*(?:=\s*|\s+)(.*?)\s*$")
# ``ssh -G`` keys that are useful to show an operator. Everything else in the
# resolved configuration stays out of API responses.
_RESOLVED_KEYS = {
    "hostname",
    "user",
    "port",
    "identityfile",
    "proxyjump",
    "hostkeyalias",
    "stricthostkeychecking",
    "controlmaster",
    "serveraliveinterval",
    "batchmode",
}

_DEFAULT_VALUES = {"", "none", "no", "false", "0"}
# Keys ``ssh -G`` lists when a host sets no IdentityFile of its own.
_DEFAULT_IDENTITY_NAMES = {
    "id_rsa",
    "id_ecdsa",
    "id_ecdsa_sk",
    "id_ed25519",
    "id_ed25519_sk",
    "id_xmss",
    "id_dsa",
}

ProbeStatus = Literal[
    "reachable",
    "unreachable",
    "auth_failed",
    "host_key_untrusted",
    "error",
]


@dataclass(frozen=True)
class SshConfigHost:
    """One concrete ``Host`` line. ``alias`` is its first concrete name."""

    alias: str
    aliases: tuple[str, ...]
    comment: str
    source: str
    line: int


@dataclass
class SshConfigScan:
    path: str
    exists: bool
    hosts: list[SshConfigHost] = field(default_factory=list)
    skipped_patterns: list[str] = field(default_factory=list)
    skipped_match_blocks: int = 0
    files_read: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ResolvedSshHost:
    alias: str
    hostname: str
    user: str
    port: int
    identity_files: tuple[str, ...]
    options: dict[str, str]


@dataclass(frozen=True)
class SshProbeResult:
    alias: str
    status: ProbeStatus
    latency_ms: int | None
    system: str = ""
    os_version: str = ""
    arch: str = ""
    model: str = ""
    tools: tuple[str, ...] = ()
    passwordless_sudo: bool | None = None
    detail: str = ""
    # ``ready``, ``stopped`` (installed, not running), ``missing``,
    # ``unsupported`` (neither Linux nor macOS) or ``""`` when unknown.
    memory_runner: str = ""
    memory_runner_detail: str = ""
    memory_capacity_bytes: int | None = None
    # How a ready runner bounds memory: ``kernel`` (Linux cgroup) or
    # ``watchdog`` (macOS best-effort sampling and process-tree kill).
    memory_enforcement: str = ""


def config_path(path: Path | str | None = None) -> Path:
    return Path(path or DEFAULT_CONFIG_PATH).expanduser()


def _split_args(value: str) -> list[str]:
    try:
        words = shlex.split(value, comments=False, posix=True)
    except ValueError:  # diagnostic-expected: unbalanced quotes
        words = value.split()
    # Like ssh, a word that starts with "#" begins a comment; one inside a
    # word does not, so shlex's own comment handling is not used.
    comment = next((i for i, word in enumerate(words) if word.startswith("#")), None)
    return words[:comment]


def _include_targets(value: str, base: Path) -> list[Path]:
    targets: list[Path] = []
    for pattern in _split_args(value):
        expanded = Path(pattern).expanduser()
        if not expanded.is_absolute():
            # Relative Include paths in a user config are relative to ~/.ssh.
            expanded = base / expanded
        targets.extend(Path(p) for p in sorted(glob.glob(str(expanded))))
    return targets


def discover_hosts(path: Path | str | None = None) -> SshConfigScan:
    """List concrete hosts from an ssh config file, following ``Include``."""

    root = config_path(path)
    scan = SshConfigScan(path=str(root), exists=root.is_file())
    if not scan.exists:
        return scan
    seen_aliases: set[str] = set()
    visited: set[Path] = set()
    base = root.parent

    def read(file: Path, depth: int) -> None:
        resolved = file.resolve()
        if resolved in visited or depth > MAX_INCLUDE_DEPTH:
            return
        visited.add(resolved)
        try:
            if file.stat().st_size > MAX_CONFIG_BYTES:
                scan.errors.append(
                    f"{file}: larger than {MAX_CONFIG_BYTES} bytes; skipped"
                )
                return
            text = file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:  # diagnostic-expected: shown as a scan error
            scan.errors.append(f"{file}: {exc.strerror or exc}")
            return
        scan.files_read.append(str(file))
        # (concrete names, line number) of the Host block being read.
        current: tuple[list[str], int] | None = None
        # Only comments between a Host line and its first directive describe
        # that host; later ones usually introduce the next block.
        comments: list[str] = []
        collecting = False

        def flush() -> None:
            nonlocal current
            if current is not None:
                names, line = current
                fresh = [name for name in names if name not in seen_aliases]
                if fresh:
                    seen_aliases.update(fresh)
                    scan.hosts.append(
                        SshConfigHost(
                            alias=fresh[0],
                            aliases=tuple(fresh),
                            comment=" ".join(comments).strip(),
                            source=str(file),
                            line=line,
                        )
                    )
            current = None
            comments.clear()

        for number, raw in enumerate(text.splitlines(), start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                if current is not None and collecting:
                    comments.append(stripped.lstrip("#").strip())
                continue
            match = _KEYWORD.match(raw)
            if not match:
                continue
            keyword, value = match.group(1).lower(), match.group(2)
            collecting = keyword == "host"
            if keyword == "host":
                flush()
                names: list[str] = []
                for name in _split_args(value):
                    if _WILDCARD.search(name):
                        if name not in scan.skipped_patterns:
                            scan.skipped_patterns.append(name)
                    else:
                        names.append(name)
                current = (names, number) if names else None
            elif keyword == "match":
                flush()
                scan.skipped_match_blocks += 1
            elif keyword == "include":
                flush()
                for target in _include_targets(value, base):
                    read(target, depth + 1)
        flush()

    read(root, 0)
    return scan


def ssh_binary() -> str | None:
    return shutil.which("ssh")


def _base_command(path: Path | str | None) -> list[str]:
    binary = ssh_binary()
    if binary is None:
        raise FileNotFoundError("The ssh client is not installed on the Core host.")
    command = [binary]
    root = config_path(path)
    if root != config_path(None):
        command += ["-F", str(root)]
    return command


def parse_resolved_config(alias: str, output: str) -> ResolvedSshHost:
    values: dict[str, list[str]] = {}
    for line in output.splitlines():
        key, _, value = line.strip().partition(" ")
        key = key.lower()
        if key in _RESOLVED_KEYS and value:
            values.setdefault(key, []).append(value.strip())
    home = str(Path.home())

    def first(key: str, default: str = "") -> str:
        return values.get(key, [default])[0]

    identity_files = tuple(
        path.replace(home, "~", 1) if path.startswith(home) else path
        for path in values.get("identityfile", [])
    )
    if len(identity_files) > 1 and all(
        path.startswith("~/.ssh/") and path[len("~/.ssh/") :] in _DEFAULT_IDENTITY_NAMES
        for path in identity_files
    ):
        identity_files = ()
    options = {
        key: first(key)
        for key in sorted(_RESOLVED_KEYS - {"hostname", "user", "port", "identityfile"})
        if key in values and first(key).lower() not in _DEFAULT_VALUES
    }
    try:
        port = int(first("port", "22"))
    except ValueError:  # diagnostic-expected: default port
        port = 22
    return ResolvedSshHost(
        alias=alias,
        hostname=first("hostname", alias),
        user=first("user"),
        port=port,
        identity_files=identity_files,
        options=options,
    )


def resolve_host(alias: str, path: Path | str | None = None) -> ResolvedSshHost:
    """Ask the system client what it would use for ``alias`` (no connection)."""

    _validate_alias(alias)
    completed = subprocess.run(
        [*_base_command(path), "-G", "--", alias],
        capture_output=True,
        text=True,
        timeout=RESOLVE_TIMEOUT_SECONDS,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    if completed.returncode != 0:
        raise ValueError(completed.stderr.strip() or f"ssh -G {alias} failed")
    return parse_resolved_config(alias, completed.stdout)


def _local_host_names() -> set[str]:
    import socket

    names = {"localhost", "localhost.localdomain", "::1", "0.0.0.0"}
    hostname = socket.gethostname().strip().rstrip(".").casefold()
    if hostname:
        short = hostname.split(".", 1)[0]
        # ``<name>.local`` is the machine's own mDNS name.
        names |= {hostname, short, f"{short}.local"}
    return names


# Tool lists are rebuilt every turn; ``ssh -G`` runs at most once a minute per alias.
_CORE_HOST_CACHE_SECONDS = 60.0
_core_host_cache: dict[tuple[str, str], tuple[float, bool]] = {}


def is_core_host(alias: str, path: Path | str | None = None) -> bool:
    """Whether ``alias`` connects back to the machine Core runs on.

    Compares the ``ssh -G`` HostName with this machine's own names and
    loopback addresses, without a DNS lookup. Unknown counts as another host.
    """

    key = (alias, str(config_path(path)))
    now = time.monotonic()
    cached = _core_host_cache.get(key)
    if cached is not None and now - cached[0] < _CORE_HOST_CACHE_SECONDS:
        return cached[1]
    try:
        hostname = resolve_host(alias, path).hostname
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ):  # diagnostic-expected: an unresolvable alias is described as another host
        result = False
    else:
        name = hostname.strip().rstrip(".").casefold()
        result = name.startswith("127.") or name in _local_host_names()
    _core_host_cache[key] = (now, result)
    return result


def _validate_alias(alias: str) -> None:
    if (
        not alias
        or alias.startswith("-")
        or any(c.isspace() for c in alias)
        or _WILDCARD.search(alias)
    ):
        raise ValueError(f"Invalid SSH host alias: {alias!r}")


def remote_command_argv(
    alias: str,
    command: str,
    *,
    cwd: str | None = None,
    path: Path | str | None = None,
    connect_timeout: int = CONNECT_TIMEOUT_SECONDS,
    options: tuple[str, ...] = (),
) -> list[str]:
    """Build a non-interactive ``ssh`` invocation that runs ``command`` in ``/bin/sh``.

    The remote login shell may be zsh, fish, or anything else, so the command is
    handed to ``/bin/sh -c`` as one quoted word; ``cwd`` is entered first when
    given (a leading ``~`` is expanded by the remote shell). ``options`` are
    extra ``-o`` settings.
    """

    _validate_alias(alias)
    extra = [part for option in options for part in ("-o", option)]
    return [
        *_base_command(path),
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        *extra,
        "-T",
        "--",
        alias,
        f"exec /bin/sh -c {shlex.quote(remote_script(command, cwd))}",
    ]


def remote_script(command: str, cwd: str | None) -> str:
    """``command`` preceded by entering ``cwd`` (``~`` is the remote home).

    ``cd dir && command`` would guard only the command's first part: after
    ``a; b``, ``a || b`` or a line break the rest would run in the home
    folder. The script therefore ends when the folder cannot be entered.
    """

    target = (cwd or "").strip()
    if not target:
        return command
    if target == "~" or target.startswith("~/"):
        quoted = '"$HOME"' + shlex.quote(target[1:])
    elif target.startswith("/"):
        quoted = shlex.quote(target)
    else:
        # Never an option, ``-`` (the previous folder) or a CDPATH match.
        quoted = "./" + shlex.quote(target)
    message = shlex.quote(f"The command was not run: cannot enter {target}")
    return f"cd {quoted} || {{ printf '%s\\n' {message} >&2; exit 1; }}\n{command}"


_PROBE_SCRIPT = r"""
echo "system=$(uname -s)"
echo "arch=$(uname -m)"
if command -v sw_vers >/dev/null 2>&1; then echo "os=macOS $(sw_vers -productVersion)";
elif [ -r /etc/os-release ]; then . /etc/os-release; echo "os=${PRETTY_NAME:-$NAME}"; fi
model=$(sysctl -n hw.model 2>/dev/null || tr -d '\000' </sys/firmware/devicetree/base/model 2>/dev/null)
echo "model=$model"
tools=""
for t in python3 git rsync docker xcrun gcc clang make; do command -v "$t" >/dev/null 2>&1 && tools="$tools $t"; done
echo "tools=$tools"
if sudo -n true >/dev/null 2>&1; then echo "sudo=yes"; else echo "sudo=no"; fi
case "$(uname -s)" in
Linux) runner=/usr/lib/nebula/memory-runner/host_memory_runner.py ;;
Darwin) runner="$HOME/Library/Application Support/Nebula/memory-runner/mac_memory_watchdog.py" ;;
*) runner= ;;
esac
if [ -z "$runner" ]; then echo "memory_runner=unsupported";
elif [ ! -r "$runner" ]; then echo "memory_runner=missing";
else echo "memory_runner=$(echo '{"op":"info"}' | /usr/bin/python3 -I "$runner" client 2>&1 | tail -n 1)"; fi
""".strip()


def classify_ssh_failure(stderr: str) -> ProbeStatus:
    text = stderr.lower()
    if (
        "host key verification failed" in text
        or "remote host identification has changed" in text
    ):
        return "host_key_untrusted"
    if "permission denied" in text or "too many authentication failures" in text:
        return "auth_failed"
    if any(
        marker in text
        for marker in (
            "could not resolve hostname",
            "timed out",
            "no route to host",
            "connection refused",
            "network is unreachable",
            "connection closed",
        )
    ):
        return "unreachable"
    return "error"


def parse_probe_output(alias: str, output: str, latency_ms: int) -> SshProbeResult:
    facts: dict[str, str] = {}
    for line in output.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in {
            "system",
            "arch",
            "os",
            "model",
            "tools",
            "sudo",
            "memory_runner",
        }:
            facts[key] = value.strip()
    runner, runner_detail, capacity, enforcement = parse_memory_runner(
        facts.get("memory_runner", "")
    )
    return SshProbeResult(
        alias=alias,
        status="reachable",
        latency_ms=latency_ms,
        system=facts.get("system", ""),
        os_version=facts.get("os", ""),
        arch=facts.get("arch", ""),
        model=facts.get("model", ""),
        tools=tuple(facts.get("tools", "").split()),
        passwordless_sudo=None if "sudo" not in facts else facts["sudo"] == "yes",
        memory_runner=runner,
        memory_runner_detail=runner_detail,
        memory_capacity_bytes=capacity,
        memory_enforcement=enforcement,
    )


# What a runner installed before SSH support (#1533) prints when Core calls its
# ``client`` mode: the daemon's argparse usage error.
_OUTDATED_RUNNER_MARKER = "the following arguments are required: --client-user"


def is_outdated_runner_output(text: str) -> bool:
    """Whether ``text`` is a pre-``client`` runner rejecting ``client`` mode."""

    return _OUTDATED_RUNNER_MARKER in text


def parse_memory_runner(value: str) -> tuple[str, str, int | None, str]:
    """The probe's memory-runner line as ``(status, detail, capacity, enforcement)``.

    ``enforcement`` is ``kernel`` for the Linux cgroup runner and ``watchdog``
    for the macOS best-effort watchdog; both are ``ready``.
    """

    import json

    if not value:
        return "", "", None, ""
    if value in {"missing", "unsupported"}:
        return value, "", None, ""
    if is_outdated_runner_output(value):
        return (
            "stopped",
            "Installed before SSH command support, so commands are held. "
            "Install memory runner again to update it; that restarts the "
            "runner and ends commands it is running.",
            None,
            "",
        )
    try:
        reply = json.loads(value)
    except ValueError:  # diagnostic-expected: shown as the runner's state
        return "stopped", value[:500], None, ""
    result = reply.get("result") if isinstance(reply, dict) else None
    if (
        isinstance(result, dict)
        and reply.get("ok") is True
        and result.get("protocol") == "nebula.memory-runner/v1"
    ):
        enforcement = (
            "kernel"
            if result.get("kernel_enforced") is True
            else "watchdog"
            if result.get("enforcement") == "watchdog"
            else ""
        )
        if enforcement:
            capacity = result.get("capacity_bytes")
            return (
                "ready",
                "",
                capacity if type(capacity) is int else None,
                enforcement,
            )
    detail = reply.get("detail") if isinstance(reply, dict) else None
    return "stopped", str(detail or value)[:500], None, ""


def probe_host(alias: str, path: Path | str | None = None) -> SshProbeResult:
    """Connect once and fingerprint the host: OS, architecture, model, tools."""

    argv = remote_command_argv(alias, _PROBE_SCRIPT, path=path)
    started = time.monotonic()
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:  # diagnostic-expected: unreachable
        return SshProbeResult(
            alias=alias,
            status="unreachable",
            latency_ms=None,
            detail=f"No response within {int(PROBE_TIMEOUT_SECONDS)} seconds.",
        )
    latency_ms = int((time.monotonic() - started) * 1000)
    if completed.returncode == 255:
        stderr = completed.stderr.strip()
        return SshProbeResult(
            alias=alias,
            status=classify_ssh_failure(stderr),
            latency_ms=None,
            detail=stderr.splitlines()[-1] if stderr else "ssh exited with status 255.",
        )
    return parse_probe_output(alias, completed.stdout, latency_ms)
