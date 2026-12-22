"""What managed memory jobs need from Podman that Docker's daemon provides.

Podman has no daemon, so nothing supplies a persistent authority ID, a refreshed
``HostConfig`` after ``update``, or a dependable ``OOMKilled`` flag on cgroup v2.
The store that holds the container, and the kernel, are the authorities instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from typing import Any

_MARKER = ".nebula-memory-authority"
_DATABASES = ("db.sql", "libpod/bolt_state.db")
CGROUP_ROOT = Path("/sys/fs/cgroup")


def is_podman(runner) -> bool:
    profile = getattr(runner, "profile", None)
    return profile is not None and profile.runtime_type.value == "podman"


def _configuration_key(runner) -> tuple:
    """Everything that decides which store and limits a local Podman uses."""
    home = Path(os.environ.get("HOME") or Path.home())
    paths = [Path(runner.profile.executable)]
    for directory in (
        Path("/usr/share/containers"),
        Path("/etc/containers"),
        home / ".config/containers",
    ):
        for name in ("storage.conf", "containers.conf"):
            paths += [directory / name, directory / (name + ".d")]
            paths += sorted((directory / (name + ".d")).glob("*.conf"))
    state = []
    for path in paths:
        try:
            found = path.stat()
        except OSError:
            # diagnostic-expected: most configuration files are optional.
            state.append((str(path), None))
        else:
            state.append((str(path), (found.st_ino, found.st_size, found.st_mtime_ns)))
    return (
        os.geteuid(),
        str(home),
        os.environ.get("XDG_RUNTIME_DIR"),
        runner.profile.socket,
        runner.profile.context,
        *state,
    )


_known: dict[tuple, dict[str, Any]] = {}


async def podman_info(runner) -> dict[str, Any] | None:
    """Host and store facts; None when Podman could not answer.

    ``podman info`` can take seconds, and one job needs these facts many times.
    An answer that supports limits is reused until Podman's configuration changes;
    the job's own guard still verifies the kernel limits before each release.
    """
    key = _configuration_key(runner)
    if key in _known:
        return _known[key]
    # Some Podman builds can block while serializing the full document.
    output, _error, code = await runner._capture(
        "info", "--format", '{"host":{{json .Host}},"store":{{json .Store}}}'
    )
    if code:
        return None
    document = json.loads(output)
    if not isinstance(document, dict):
        return None
    if "memory" in (document.get("host", {}).get("cgroupControllers") or []):
        _known.clear()
        _known[key] = document
    return document


def store_identity(document: dict[str, Any], *, create: bool = False) -> str | None:
    """Name the exact container store that can prove a container is gone.

    "No such container" only means removed in the store that created it. A random
    marker inside the store tells it apart from a reset, replaced or different
    store at the same path. Recovery only reads the marker, so a lost store keeps
    its jobs charged.
    """
    host, store = document.get("host", {}), document.get("store", {})
    if (
        host.get("serviceIsRemote") is not False
        or host.get("security", {}).get("rootless") is not True
        # Containers of a transient store are forgotten with its runtime directory.
        or store.get("transientStore") is True
        or not isinstance(store.get("graphRoot"), str)
    ):
        return None
    root = Path(store["graphRoot"])
    database = next(
        (root / name for name in _DATABASES if (root / name).exists()), None
    )
    if database is None:
        return None
    marker = root / _MARKER
    try:
        if create and not marker.exists():
            descriptor, temporary = tempfile.mkstemp(prefix=_MARKER, dir=root)
            try:
                with os.fdopen(descriptor, "w") as output:
                    output.write(secrets.token_hex(32))
                    output.flush()
                    os.fsync(output.fileno())
                os.link(temporary, marker)
            except FileExistsError:
                # diagnostic-expected: another worker marked the store first.
                pass
            finally:
                os.unlink(temporary)
        value = marker.read_text(encoding="ascii")
        inode = database.stat().st_ino
    except (OSError, UnicodeError):
        # diagnostic-expected: an unreadable store has no identity; work is held.
        return None
    if not re.fullmatch(r"[a-f0-9]{64}", value):
        return None
    parts = [value, str(os.geteuid()), str(root), str(inode)]
    return "podman:" + hashlib.sha256("\0".join(parts).encode()).hexdigest()


async def podman_identity(runner, *, create: bool = False) -> str | None:
    """The local store's identity, or None for remote and Machine connections."""
    if runner.profile.socket is not None or runner.profile.context is not None:
        return None
    document = await podman_info(runner)
    return None if document is None else store_identity(document, create=create)


def _group_populated(container_id: str) -> bool:
    names = {f"libpod-{container_id}", f"libpod-{container_id}.scope"}
    for directory, children, _files in os.walk(CGROUP_ROOT):
        for name in names.intersection(children):
            try:
                events = (Path(directory) / name / "cgroup.events").read_text()
            except OSError:
                # diagnostic-expected: the kernel removed the group while it was read.
                continue
            if "populated 0" not in events:
                return True
    return False


async def group_is_empty(container_id: str) -> bool:
    """Whether the kernel holds no process of a removed container.

    Podman can forget a live container whose runtime directory was wiped, so its
    own answer is not proof that the processes ended.
    """
    for _ in range(20):
        if not await asyncio.to_thread(_group_populated, container_id):
            return True
        await asyncio.sleep(0.1)
    return False
