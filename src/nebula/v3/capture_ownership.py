"""Which Core process owns a command capture directory, and whether it ended.

Every project worker, and every release running side by side during a rolling
upgrade, writes command output under one captures root. A directory's name
therefore carries the launcher that made it (PID, kernel birth and PID
namespace), written in the same step that creates the directory. A sweep
deletes only what a launcher proven to have ended left behind; anything it
cannot prove stays.

Directories made by releases before this carry no launcher. They may belong to
a live older worker, so a sweep only notes the kernel boot it saw them in. No
process survives its kernel, so one noted in an earlier boot is stale. A host
that exposes no boot identity keeps them.
"""

from __future__ import annotations

import functools
import os
import re
import tempfile
from pathlib import Path

from .process_identity import (
    ProcessIdentityUnavailable,
    birth_boot,
    launch_owner_ended,
    origin_boot,
    process_birth,
    process_origin,
    same_process,
)

_SEEN_BOOT = ".seen-boot"
_PROCESS_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_UNOWNED = re.compile(_PROCESS_ID + r"-[a-z0-9_]{8}")
# Older releases sweep only names shaped like ``_UNOWNED``, so one started
# beside this release leaves these alone.
_OWNED = re.compile(
    _PROCESS_ID + r"-[a-z0-9_]{8}@([0-9]{1,10})@([A-Za-z0-9.-]+)@([A-Za-z0-9.-]*)"
)


@functools.cache
def _launcher(pid: int) -> str:
    """This process as a directory-name suffix. ``pid`` keys the cache by fork."""

    try:
        birth = process_birth(pid) or "unknown"
    except ProcessIdentityUnavailable:
        # diagnostic-expected: without a birth identity the directory is never swept.
        birth = "unknown"
    # No part contains a dot, so the colons can be read back.
    parts = (str(pid), birth, process_origin() or "")
    return "@" + "@".join(part.replace(":", ".") for part in parts)


def create_capture_directory(root: Path, process_id: str) -> Path:
    return Path(
        tempfile.mkdtemp(
            prefix=f"{process_id}-", suffix=_launcher(os.getpid()), dir=root
        )
    )


def _launcher_ended(pid: int, birth: str, origin: str | None) -> bool:
    if birth == "unknown":
        return False
    try:
        if birth_boot(birth) is not None:
            # On Linux a PID proves nothing outside the namespace that issued it.
            return launch_owner_ended(origin, pid, birth)
        return not same_process(pid, birth)
    except (ProcessIdentityUnavailable, ValueError):
        # diagnostic-expected: an unreadable process is not a proven end.
        return False


def _seen_in_earlier_boot(directory: Path) -> bool:
    boot = origin_boot(process_origin())
    if boot is None:
        return False
    marker = directory / _SEEN_BOOT
    try:
        descriptor = os.open(
            marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
        )
    except FileExistsError:
        # diagnostic-expected: an earlier sweep noted this directory.
        seen = marker.read_text(encoding="ascii", errors="replace").strip()
        # An empty note is one another worker is still writing.
        return bool(seen) and seen != boot
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(boot)
    return False


def abandoned_capture(entry: Path) -> bool:
    """Whether ``entry`` is a capture directory whose launcher has ended."""

    owned = _OWNED.fullmatch(entry.name)
    if owned is None and _UNOWNED.fullmatch(entry.name) is None:
        return False
    if entry.is_symlink() or not entry.is_dir():
        return False
    if owned is None:
        return _seen_in_earlier_boot(entry)
    pid, birth, origin = owned.groups()
    return _launcher_ended(
        int(pid),
        birth.replace(".", ":"),
        origin.replace(".", ":") or None,
    )
