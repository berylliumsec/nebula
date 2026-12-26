"""Builds one engagement bundle in its own process (internal).

A project worker starts this helper for each export attempt, so a bundle of
millions of records never shares the worker's memory or event loop. The
helper reads the project from the database, writes the archive, and reports
on stdout, one JSON object per line:

* ``{"event": "progress", ...}`` while it works;
* ``{"event": "done", "manifest": {...}}`` once the archive is in place;
* ``{"event": "failed", "detail": "..."}`` before a non-zero exit.

It exits when the worker that started it does, so a stopped worker never
leaves an export running behind it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .artifacts import ArtifactStore
from .database import Database
from .database_pool import PoolSettings
from .exporter import ExportError, export_engagement
from .storage import NebulaStore, NotFoundError

PARENT_CHECK_SECONDS = 2.0


def helper_command() -> list[str]:
    """The helper's command line, for both a source and a frozen Core."""

    if getattr(sys, "frozen", False):
        return [sys.executable, "engagement-export-helper"]
    return [sys.executable, "-m", "nebula.v3.engagement_export_helper"]


def helper_environment() -> dict[str, str]:
    """The worker's environment, with this process's code on the path."""

    import nebula

    environment = dict(os.environ)
    environment["PYTHONUNBUFFERED"] = "1"
    if not getattr(sys, "frozen", False):
        root = str(Path(nebula.__file__).resolve().parent.parent)
        current = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = f"{root}{os.pathsep}{current}" if current else root
    return environment


def _emit(document: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(document, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _follow_parent(parent: int) -> None:
    """Exit once the starting worker is gone; its export is then restarted."""

    while True:
        time.sleep(PARENT_CHECK_SECONDS)
        if os.getppid() != parent:
            os._exit(3)


def _database(url: str) -> Database:
    settings = None
    if url.startswith(("postgres://", "postgresql://", "postgresql+")):
        settings = PoolSettings.from_environment().auxiliary()
    # The worker's Core owns the schema; the helper only reads it.
    return Database(url, bootstrap=False, pool_settings=settings)


async def _run(arguments: argparse.Namespace) -> int:
    database = _database(arguments.database_url)
    store = NebulaStore(database)
    last = 0.0

    async def progress(detail: dict[str, Any]) -> None:
        nonlocal last
        now = time.monotonic()
        if now - last >= arguments.progress_seconds:
            last = now
            _emit({"event": "progress", **detail})

    try:
        manifest = await export_engagement(
            engagement_id=arguments.engagement_id,
            destination=Path(arguments.destination),
            store=store,
            artifact_store=ArtifactStore(Path(arguments.artifact_root)),
            include_artifact_files=arguments.include_artifact_files,
            progress=progress,
            butler_memory_path=arguments.butler_memory_path,
        )
    except (ExportError, NotFoundError) as exc:
        # diagnostic-expected: an export failure is reported to the worker, which records it.
        _emit({"event": "failed", "detail": str(exc)[:2000]})
        return 1
    finally:
        await database.dispose()
    summary = manifest.model_dump(mode="json")
    files = summary.pop("files")
    summary["file_count"] = sum(1 for name in files if name.startswith("blobs/"))
    _emit({"event": "done", "manifest": summary})
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="engagement-export-helper")
    parser.add_argument("--engagement-id", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--butler-memory-path")
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument(
        "--include-artifact-files", action=argparse.BooleanOptionalAction, default=True
    )
    parser.add_argument("--progress-seconds", type=float, default=2.0)
    arguments = parser.parse_args(argv)
    threading.Thread(
        target=_follow_parent, args=(arguments.parent_pid,), daemon=True
    ).start()
    if os.getppid() != arguments.parent_pid:
        os._exit(3)
    raise SystemExit(asyncio.run(_run(arguments)))


if __name__ == "__main__":
    main()
