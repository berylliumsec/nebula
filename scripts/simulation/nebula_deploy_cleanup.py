"""Remove what a Core deployment created once nothing uses it.

The operator keeps no rollback releases: after a deployment, everything it
built is deleted except what the running Core uses right now. That is the
foreground supervisor's release, the API and execution versions Core reports
(resident, target, owned by a project, or still being handed off), the pending
candidate, and an unfinished deployment's own target and start. A path that a
running process still has as its executable, working directory, mapped file or
open file is never deleted, whatever its version.

``plan_cleanup`` only reads; ``execute_cleanup`` deletes what a plan selected.
Both take every root and probe as arguments so tests run without the host.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, Callable, Iterable

SHA = re.compile(r"[0-9a-f]{40}\Z")
# Temporary paths the deployer writes with its own process ID.
RELEASE_STAGING = re.compile(r"\.(?P<sha>[0-9a-f]{40})\.(?P<pid>[0-9]+)\.new\Z")
SOURCE_ARCHIVE = re.compile(r"\.source-[0-9a-f]{40}\.(?P<pid>[0-9]+)\.tar\Z")
CURRENT_SWAP = re.compile(r"\.current\.(?P<pid>[0-9]+)\.new\Z")
ATOMIC_JSON = re.compile(r"\.[A-Za-z0-9][A-Za-z0-9._-]*\.json\.(?P<pid>[0-9]+)\.tmp\Z")
SNAPSHOT = re.compile(r"(?:initial|pre|post|operator-pre)-[A-Za-z0-9._-]+\Z")
SNAPSHOT_STAGING = re.compile(
    r"\.[A-Za-z0-9][A-Za-z0-9._-]*\.(?P<pid>[0-9]+)\.partial\Z"
)
# Poetry's own environment name for a project directory (EnvManager).
POETRY_PROJECT = "nebula-ai"


@dataclass(frozen=True)
class CleanupRoots:
    root: Path
    candidates: Path
    releases: Path
    core_releases: Path
    backups: Path
    poetry_virtualenvs: Path | None = None

    def resolved(self) -> CleanupRoots:
        """The same roots without symlinks, as /proc and mountinfo name them."""
        venvs = self.poetry_virtualenvs
        return CleanupRoots(
            root=self.root.resolve(),
            candidates=self.candidates.resolve(),
            releases=self.releases.resolve(),
            core_releases=self.core_releases.resolve(),
            backups=self.backups.resolve(),
            poetry_virtualenvs=venvs.resolve() if venvs is not None else None,
        )


@dataclass
class Entry:
    kind: str
    path: Path
    action: str  # "delete" or "keep"
    reason: str
    version: str | None = None
    pids: list[int] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "kind": self.kind,
            "path": str(self.path),
            "reason": self.reason,
        }
        if self.version is not None:
            value["version"] = self.version
        if self.pids:
            value["pids"] = self.pids[:16]
        return value


def poetry_env_name(project: Path, name: str = POETRY_PROJECT) -> str:
    """The name Poetry gives a project's virtualenv, without the -pyX.Y tail."""
    sanitized = re.sub(r'[ $`!*@"\\\r\n\t]', "_", name.lower())[:42]
    normalized = os.path.normcase(os.path.realpath(project))
    digest = hashlib.sha256(normalized.encode()).digest()
    return f"{sanitized}-{base64.urlsafe_b64encode(digest).decode()[:8]}"


def versions_in_use(
    record: dict[str, Any],
    status: dict[str, Any] | None,
    host_version: str | None,
) -> dict[str, str]:
    """Every release version the running Core or this deployment still needs.

    ``status`` is Core's authenticated deployment status, or None where the
    host has none (legacy mode). The value is why each version is kept.
    """
    keep: dict[str, str] = {}

    def add(version: Any, reason: str) -> None:
        if isinstance(version, str) and version:
            keep.setdefault(version, reason)

    add(host_version, "foreground supervisor release (current)")
    add(record.get("active"), "active release")
    add(record.get("pending"), "pending candidate")
    if record.get("promoting"):
        add(record.get("promoting"), "legacy promotion in progress")
        add(record.get("previous"), "legacy promotion's restore target")
    journal = record.get("runtime_deployment")
    if isinstance(journal, dict) and journal.get("state") != "complete":
        add(journal.get("version"), "unfinished deployment target")
        add(journal.get("previous"), "unfinished deployment's starting release")
    activation = record.get("host_activation")
    if isinstance(activation, dict) and activation.get("state") != "complete":
        add(activation.get("version"), "host activation in progress")
        add(activation.get("previous_version"), "host activation's restore target")
    if isinstance(status, dict):
        add(status.get("api_version"), "API version")
        add(status.get("target_execution_version"), "execution target")
        for version in status.get("resident_versions") or []:
            add(version, "resident execution version")
        for process in status.get("processes") or []:
            if isinstance(process, dict):
                add(process.get("version"), f"live {process.get('role')} worker")
        for project in status.get("projects") or []:
            if isinstance(project, dict):
                add(project.get("runtime_version"), "project owner's version")
                add(project.get("target_version"), "project handoff target")
    return keep


def process_references(proc_root: Path = Path("/proc")) -> dict[str, set[int]]:
    """Paths each readable process uses: exe, cwd, root, open files, mappings."""
    references: dict[str, set[int]] = {}

    def note(path: str, pid: int) -> None:
        if path.endswith(" (deleted)"):
            path = path[: -len(" (deleted)")]
        if path.startswith("/"):
            references.setdefault(os.path.normpath(path), set()).add(pid)

    try:
        pids = [int(name) for name in os.listdir(proc_root) if name.isdigit()]
    except OSError:
        return references
    for pid in pids:
        base = proc_root / str(pid)
        for link in ("exe", "cwd", "root"):
            try:
                note(os.readlink(base / link), pid)
            except OSError:
                pass
        try:
            for descriptor in os.listdir(base / "fd"):
                try:
                    note(os.readlink(base / "fd" / descriptor), pid)
                except OSError:
                    pass
        except OSError:
            pass
        try:
            with open(base / "maps", encoding="utf-8", errors="replace") as maps:
                for line in maps:
                    parts = line.split(None, 5)
                    if len(parts) == 6:
                        note(parts[5].strip(), pid)
        except OSError:
            pass
    return references


def _users(references: dict[str, set[int]]) -> dict[str, set[int]]:
    """Index each referenced path's ancestors, so a lookup is one dict read."""
    users: dict[str, set[int]] = {}
    for path, pids in references.items():
        if path == "/":
            # A process rooted at / uses every path; that says nothing.
            continue
        current = path
        while current not in ("/", ""):
            users.setdefault(current, set()).update(pids)
            current = os.path.dirname(current)
    return users


def _mount_points(mountinfo: Path = Path("/proc/self/mountinfo")) -> set[str]:
    try:
        lines = mountinfo.read_text().splitlines()
    except OSError:
        return set()
    return {
        line.split()[4].replace("\\040", " ") for line in lines if len(line.split()) > 4
    }


def plan_cleanup(
    roots: CleanupRoots,
    *,
    keep_versions: dict[str, str] | None,
    snapshots: bool,
    keep_snapshots: Iterable[Path] = (),
    hold_snapshots: str | None = None,
    references: dict[str, set[int]] | None = None,
    alive: Callable[[int], bool] | None = None,
    mounts: set[str] | None = None,
    venv_shas: Iterable[str] = (),
) -> list[Entry]:
    """Classify every deployment artifact as delete or keep, without deleting.

    ``keep_versions`` None means Core's versions are unknown: every release
    is then kept. ``snapshots`` False leaves rollback snapshots untouched;
    ``hold_snapshots`` names why all of them must stay (an unverified legacy
    cutover). ``venv_shas`` adds commits whose candidate Poetry environments
    may remain after the checkout itself is gone.
    """
    roots = roots.resolved()
    users = _users(references if references is not None else process_references())
    mounts = mounts if mounts is not None else _mount_points()
    alive = alive or _pid_alive
    kept_snapshots = {Path(path).resolve() for path in keep_snapshots}
    entries: list[Entry] = []

    def children(directory: Path) -> list[Path]:
        try:
            return sorted(directory.iterdir(), key=lambda path: path.name)
        except FileNotFoundError:
            return []

    def unsafe(path: Path) -> str | None:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return "vanished"
        if stat.S_ISLNK(mode):
            return "symlink needs review"
        resolved = str(path)
        if any(m == resolved or m.startswith(resolved + "/") for m in mounts):
            return "mount point needs review"
        pids = users.get(os.path.normpath(resolved))
        if pids:
            return "in use by a running process"
        return None

    def add(kind: str, path: Path, reason: str | None, version=None) -> None:
        problem = unsafe(path) if reason is None else None
        if reason is None and problem is None:
            entries.append(Entry(kind, path, "delete", "unused", version))
            return
        entries.append(
            Entry(
                kind,
                path,
                "keep",
                reason or problem or "",
                version,
                sorted(users.get(os.path.normpath(str(path)), ())),
            )
        )

    def temporary(kind: str, path: Path, pid: int) -> None:
        if pid == os.getpid() or alive(pid):
            add(kind, path, f"owned by running process {pid}")
        else:
            add(kind, path, None)

    candidate_shas = set(venv_shas)
    for path in children(roots.candidates):
        if SHA.fullmatch(path.name):
            candidate_shas.add(path.name)
            add("candidate", path, None, path.name)
        else:
            add("candidate", path, "unfamiliar name needs review")

    for kind, directory in (
        ("release", roots.releases),
        ("core_release", roots.core_releases),
    ):
        for path in children(directory):
            staging = RELEASE_STAGING.fullmatch(path.name)
            if staging and kind == "release":
                temporary("release_staging", path, int(staging["pid"]))
            elif path.name.startswith(".staging-") and kind == "core_release":
                add(kind, path, "Core's own install in progress")
            elif not SHA.fullmatch(path.name):
                add(kind, path, "unfamiliar name needs review")
            elif keep_versions is None:
                add(kind, path, "Core's versions are unknown", path.name)
            elif path.name in keep_versions:
                add(kind, path, keep_versions[path.name], path.name)
            else:
                add(kind, path, None, path.name)

    for path in children(roots.backups):
        partial = SNAPSHOT_STAGING.fullmatch(path.name)
        if partial:
            temporary("snapshot_staging", path, int(partial["pid"]))
        elif not snapshots:
            add("snapshot", path, "no promotion ran; snapshots are left alone")
        elif hold_snapshots:
            add("snapshot", path, hold_snapshots)
        elif path in kept_snapshots:
            add("snapshot", path, "backup the operator requested for this run")
        elif not SNAPSHOT.fullmatch(path.name) or not path.is_dir():
            add("snapshot", path, "unfamiliar name needs review")
        else:
            add("snapshot", path, None)

    for path in children(roots.root):
        for pattern, kind in (
            (SOURCE_ARCHIVE, "source_archive"),
            (CURRENT_SWAP, "current_swap"),
            (ATOMIC_JSON, "state_temporary"),
        ):
            match = pattern.fullmatch(path.name)
            if match:
                temporary(kind, path, int(match["pid"]))
                break

    if roots.poetry_virtualenvs is not None and candidate_shas:
        names = {poetry_env_name(roots.candidates / sha): sha for sha in candidate_shas}
        for path in children(roots.poetry_virtualenvs):
            prefix, _, python = path.name.rpartition("-py")
            sha = names.get(prefix)
            if sha is not None and re.fullmatch(r"[0-9]+\.[0-9]+", python):
                add("candidate_venv", path, None, sha)
    return entries


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def disk_usage(path: Path) -> int:
    """Allocated bytes under ``path``, like ``du``; symlinks are not followed."""
    try:
        details = path.lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISDIR(details.st_mode):
        return details.st_blocks * 512
    seen: set[tuple[int, int]] = set()
    total = details.st_blocks * 512
    for directory, dirs, files in os.walk(path, followlinks=False):
        for name in [*dirs, *files]:
            try:
                item = os.lstat(os.path.join(directory, name))
            except OSError:
                continue
            key = (item.st_dev, item.st_ino)
            if item.st_nlink > 1:
                if key in seen:
                    continue
                seen.add(key)
            total += item.st_blocks * 512
    return total


def remove_path(path: Path) -> None:
    """Delete one artifact, including read-only immutable release trees."""
    details = path.lstat()
    if not stat.S_ISDIR(details.st_mode):
        path.unlink()
        return
    device = details.st_dev
    for directory, dirs, _files in os.walk(path, followlinks=False):
        current = Path(directory)
        if current.lstat().st_dev != device:
            raise RuntimeError(f"{current} is on another filesystem")
        current.chmod(0o700)
        for name in dirs:
            child = current / name
            if not child.is_symlink():
                child.chmod(0o700)
    shutil.rmtree(path)


def execute_cleanup(
    entries: list[Entry],
    *,
    remove_candidate: Callable[[Path], None] | None = None,
    measure: Callable[[Path], int] = disk_usage,
    remove: Callable[[Path], None] = remove_path,
    delete: bool = True,
) -> dict[str, Any]:
    """Delete the selected entries; a failure is reported, never raised.

    ``remove_candidate`` detaches a candidate Git worktree before its files
    are removed. ``delete`` False reports the plan with sizes (a dry run).
    """
    removed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    kept = [entry.report() for entry in entries if entry.action == "keep"]
    selected = [entry for entry in entries if entry.action == "delete"]
    for entry in selected:
        size = measure(entry.path)
        item = {**entry.report(), "bytes": size}
        if not delete:
            removed.append(item)
            continue
        try:
            if entry.kind == "candidate" and remove_candidate is not None:
                remove_candidate(entry.path)
            if entry.path.exists() or entry.path.is_symlink():
                remove(entry.path)
        except (OSError, RuntimeError) as error:
            failed.append({**item, "error": str(error)[:300]})
            continue
        removed.append(item)
    total = sum(item["bytes"] for item in removed)
    return {
        "status": "dry_run" if not delete else "incomplete" if failed else "complete",
        ("would_remove" if not delete else "removed"): removed,
        "bytes_removed" if delete else "bytes_reclaimable": total,
        "kept": kept,
        "failed": failed,
    }
