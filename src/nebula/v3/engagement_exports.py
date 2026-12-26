"""Engagement bundle exports as durable jobs that survive worker handoffs.

``POST /engagements/{id}/bundle-exports`` saves an ``EngagementExport`` and
returns at once. The project worker builds the bundle in a helper process
(``engagement_export_helper``) and records progress on the export; the
operator downloads the finished file with a plain GET, which the API worker
streams without saving it. A queued or exporting export is started again by
the project's next worker after a handoff or a restart. Building a bundle
only reads the project, so running it again is always safe.

Each project keeps only its newest finished bundle on disk: when an export
finishes, earlier bundles of the project are removed and marked ``replaced``.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from .artifacts import ArtifactStore
from .async_utils import async_done_callback
from .diagnostics import (
    create_diagnostic_task,
    gather_diagnostic,
    record_caught_exception,
)
from .domain import (
    Engagement,
    EngagementExport,
    EngagementExportStatus,
    utc_now,
)
from .engagement_export_helper import helper_command, helper_environment
from .exporter import EXCLUDED_ENTITY_KINDS
from .storage import NebulaStore, NotFoundError

ACTIVE_STATUSES = (EngagementExportStatus.QUEUED, EngagementExportStatus.EXPORTING)
# Progress is saved at most this often; the helper reports every 2 s.
PROGRESS_SAVE_SECONDS = 5.0
HELPER_STOP_SECONDS = 10.0


class ExportUnavailable(RuntimeError):
    """The bundle file of an export cannot be downloaded."""


class EngagementExportService:
    def __init__(
        self,
        *,
        store: NebulaStore,
        artifact_store: ArtifactStore,
        exports_root: Path,
        command: list[str] | None = None,
        environment: dict[str, str] | None = None,
        butler_memory_path: Path | None = None,
    ) -> None:
        # Set only where Butler's memory is a file outside the database.
        self.butler_memory_path = butler_memory_path
        self.store = store
        self.artifact_store = artifact_store
        self.exports_root = exports_root
        self.command = command
        self.environment = environment
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # The project each running export belongs to.
        self._projects: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    # -- lifecycle -------------------------------------------------------
    async def startup(self) -> None:
        """Start every queued or exporting export again; sweep partial files."""

        restart: list[EngagementExport] = []
        async for export in self.store.iter_readable_entities(
            EngagementExport,
            {"status": [status.value for status in ACTIVE_STATUSES]},
        ):
            restart.append(export)
        for engagement_id in {export.engagement_id for export in restart}:
            await asyncio.to_thread(self._sweep_partial, engagement_id)
        async with self._lock:
            for export in restart:
                if export.id not in self._tasks:
                    self._start(export)

    async def shutdown(self) -> None:
        """Stop running helpers; the next worker starts their exports again."""

        self._closed = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await gather_diagnostic(
                *tasks,
                feature="reports",
                event_code="exports.shutdown.export_failed",
                failure_message="An engagement export failed during shutdown.",
                stage="shutdown",
            )
        self._tasks.clear()

    # -- operator actions -----------------------------------------------
    async def request(
        self, engagement_id: str, *, include_artifact_files: bool
    ) -> EngagementExport:
        """Start an export, or join the project's export already running."""

        (await self.store.get(Engagement, engagement_id))
        async with self._lock:
            active = await self._active(engagement_id)
            if active is not None:
                return active
            export = await self.store.create(
                EngagementExport(
                    engagement_id=engagement_id,
                    include_artifact_files=include_artifact_files,
                    excluded_entity_kinds=sorted(EXCLUDED_ENTITY_KINDS),
                )
            )
            self._start(export)
            return export

    async def get(self, engagement_id: str, export_id: str) -> EngagementExport:
        export = await self.store.get(EngagementExport, export_id)
        if export.engagement_id != engagement_id:
            raise NotFoundError("engagement export not found")
        return export

    async def latest(self, engagement_id: str) -> EngagementExport | None:
        """The project's newest export, whatever its status."""

        newest: EngagementExport | None = None
        async for export in self.store.iter_readable_entities(
            EngagementExport, engagement_id=engagement_id
        ):
            newest = export
        return newest

    async def cancel(self, engagement_id: str, export_id: str) -> EngagementExport:
        export = await self.get(engagement_id, export_id)
        if export.status not in ACTIVE_STATUSES:
            return export
        async with self._lock:
            task = self._tasks.pop(export_id, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        export = await self.store.get(EngagementExport, export_id)
        if export.status not in ACTIVE_STATUSES:
            return export
        return await self.store.update(
            EngagementExport,
            export.id,
            {
                "status": EngagementExportStatus.CANCELLED,
                "completed_at": utc_now(),
                "error_detail": None,
            },
            expected_revision=export.revision,
        )

    async def file(
        self, engagement_id: str, export_id: str
    ) -> tuple[EngagementExport, Path]:
        export = await self.get(engagement_id, export_id)
        if export.status != EngagementExportStatus.READY or not export.file_name:
            raise ExportUnavailable("This bundle is not ready to download.")
        path = self._directory(engagement_id) / export.file_name
        if not path.is_file():
            raise ExportUnavailable(
                "This bundle's file is no longer on the Core host. Export again."
            )
        return export, path

    async def stop_project(self, engagement_id: str) -> None:
        """Stop a deleted project's running export and remove what it wrote.

        A finished bundle stays on disk: it may be the only copy left.
        """

        async with self._lock:
            tasks = [
                self._tasks.pop(export_id)
                for export_id, owner in list(self._projects.items())
                if owner == engagement_id and export_id in self._tasks
            ]
            for export_id, owner in list(self._projects.items()):
                if owner == engagement_id:
                    self._projects.pop(export_id)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.to_thread(self._sweep_partial, engagement_id)

    # -- running -----------------------------------------------------------
    async def _active(self, engagement_id: str) -> EngagementExport | None:
        async for export in self.store.iter_readable_entities(
            EngagementExport,
            {"status": [status.value for status in ACTIVE_STATUSES]},
            engagement_id=engagement_id,
        ):
            return export
        return None

    def _start(self, export: EngagementExport) -> None:
        if self._closed:
            return
        export_id = export.id
        task = create_diagnostic_task(
            self._run(export_id),
            feature="reports",
            event_code="exports.engagement_bundle",
            failure_message="An engagement bundle export stopped unexpectedly.",
            name=f"engagement-export-{export_id}",
        )
        self._tasks[export_id] = task
        self._projects[export_id] = export.engagement_id

        def forget(finished: asyncio.Task[None]) -> None:
            if self._tasks.get(export_id) is finished:
                self._tasks.pop(export_id, None)
                self._projects.pop(export_id, None)

        task.add_done_callback(async_done_callback(forget))

    def _directory(self, engagement_id: str) -> Path:
        return self.exports_root / engagement_id

    def _sweep_partial(self, engagement_id: str) -> None:
        """Remove archives a stopped helper left half-written."""

        directory = self._directory(engagement_id)
        if not directory.is_dir():
            return
        for path in directory.iterdir():
            if path.name.startswith(".") and path.name.endswith(".tmp"):
                path.unlink(missing_ok=True)

    async def _run(self, export_id: str) -> None:
        export = await self.store.get(EngagementExport, export_id)
        if export.status not in ACTIVE_STATUSES:
            return
        attempt = export.attempts + 1
        export = await self.store.update(
            EngagementExport,
            export.id,
            {
                "status": EngagementExportStatus.EXPORTING,
                "attempts": attempt,
                "phase": "records",
                "records_written": 0,
                "files_written": 0,
                "files_total": None,
                "started_at": utc_now(),
                "error_detail": None,
            },
            expected_revision=export.revision,
        )
        directory = self._directory(export.engagement_id)
        file_name = f"{export.id}-{attempt}.nebula.zip"
        destination = directory / file_name
        try:
            await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
            outcome = await self._build(export, destination)
        except asyncio.CancelledError:
            destination.unlink(missing_ok=True)
            await asyncio.to_thread(self._sweep_partial, export.engagement_id)
            raise
        except Exception as caught_error:
            # Nothing builds this export any more, so it must not stay active:
            # a new request would join it and wait forever.
            record_caught_exception(
                "reports",
                "exports.build_failed",
                "An engagement bundle export could not run.",
                caught_error,
                stage="exports",
            )
            outcome = {
                "event": "failed",
                "detail": "The bundle export could not run: "
                f"{caught_error or type(caught_error).__name__}",
            }
        if outcome.get("event") != "done":
            try:
                await self._settle(
                    export.id,
                    {
                        "status": EngagementExportStatus.FAILED,
                        "completed_at": utc_now(),
                        "error_detail": str(
                            outcome.get("detail")
                            or "The bundle export stopped before it finished."
                        )[:4000],
                    },
                )
            finally:
                destination.unlink(missing_ok=True)
            return
        manifest = outcome.get("manifest") or {}
        counts = [
            *(manifest.get("entity_counts") or {}).values(),
            *(manifest.get("record_counts") or {}).values(),
        ]
        try:
            size = destination.stat().st_size
            ready = await self._settle(
                export.id,
                {
                    "status": EngagementExportStatus.READY,
                    "phase": None,
                    "file_name": file_name,
                    "size_bytes": size,
                    "record_count": sum(
                        value for value in counts if isinstance(value, int)
                    ),
                    "file_count": manifest.get("file_count"),
                    "excluded_entity_kinds": manifest.get("excluded_entity_kinds")
                    or sorted(EXCLUDED_ENTITY_KINDS),
                    "completed_at": utc_now(),
                },
            )
        except BaseException:
            # A newer owner restarted this export (the save was fenced) or the
            # save failed: this attempt's file is never offered.
            destination.unlink(missing_ok=True)
            raise
        if ready is None:
            destination.unlink(missing_ok=True)
            return
        await self._replace_older(ready)

    async def _settle(
        self, export_id: str, changes: dict[str, Any]
    ) -> EngagementExport | None:
        """Save an outcome unless the export was cancelled meanwhile."""

        current = await self.store.get(EngagementExport, export_id)
        if current.status not in ACTIVE_STATUSES:
            return None
        return await self.store.update(
            EngagementExport,
            export_id,
            changes,
            expected_revision=current.revision,
        )

    async def _replace_older(self, ready: EngagementExport) -> None:
        async for export in self.store.iter_readable_entities(
            EngagementExport,
            {"status": EngagementExportStatus.READY.value},
            engagement_id=ready.engagement_id,
        ):
            if export.id == ready.id:
                continue
            if export.file_name:
                (self._directory(export.engagement_id) / export.file_name).unlink(
                    missing_ok=True
                )
            await self.store.update(
                EngagementExport,
                export.id,
                {"status": EngagementExportStatus.REPLACED, "file_name": None},
                expected_revision=export.revision,
            )

    async def _build(
        self, export: EngagementExport, destination: Path
    ) -> dict[str, Any]:
        command = [
            *(self.command or helper_command()),
            "--engagement-id",
            export.engagement_id,
            "--destination",
            str(destination),
            "--artifact-root",
            str(self.artifact_store.root),
            "--database-url",
            self.store.database.url,
            "--parent-pid",
            str(os.getpid()),
            "--include-artifact-files"
            if export.include_artifact_files
            else "--no-include-artifact-files",
        ]
        if self.butler_memory_path is not None:
            command += ["--butler-memory-path", str(self.butler_memory_path)]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.environment or helper_environment(),
            start_new_session=True,
        )
        outcome: dict[str, Any] = {}
        stderr_tail = bytearray()

        async def read_stderr() -> None:
            assert process.stderr is not None
            while chunk := await process.stderr.read(65536):
                stderr_tail.extend(chunk)
                del stderr_tail[:-4000]

        stderr_task = create_diagnostic_task(
            read_stderr(),
            feature="reports",
            event_code="exports.helper_stderr",
            failure_message="An engagement export helper's error output could not be read.",
            name=f"engagement-export-stderr-{export.id}",
        )
        last_saved = 0.0
        loop = asyncio.get_running_loop()
        try:
            assert process.stdout is not None
            async for line in process.stdout:
                try:
                    document = json.loads(line)
                except ValueError:
                    # diagnostic-expected: stray helper output is not a report.
                    continue
                if not isinstance(document, dict):
                    continue
                if document.get("event") == "progress":
                    now = loop.time()
                    if now - last_saved >= PROGRESS_SAVE_SECONDS:
                        last_saved = now
                        await self._save_progress(export.id, document)
                elif document.get("event") in {"done", "failed"}:
                    outcome = document
            code = await process.wait()
            await stderr_task
        except BaseException:
            await self._stop(process)
            stderr_task.cancel()
            raise
        if code != 0 and outcome.get("event") != "failed":
            detail = stderr_tail.decode(errors="replace").strip().splitlines()
            outcome = {
                "event": "failed",
                "detail": "The bundle export stopped before it finished"
                + (f" (exit {code})" if code else "")
                + (f": {detail[-1][:400]}" if detail else "."),
            }
        return outcome

    async def _save_progress(self, export_id: str, document: dict[str, Any]) -> None:
        changes: dict[str, Any] = {}
        if isinstance(document.get("phase"), str):
            changes["phase"] = document["phase"][:40]
        if isinstance(document.get("records"), int):
            changes["records_written"] = document["records"]
        if isinstance(document.get("files"), int):
            changes["files_written"] = document["files"]
        if isinstance(document.get("files_total"), int):
            changes["files_total"] = document["files_total"]
        if not changes:
            return
        try:
            await self._settle(export_id, changes)
        except Exception as caught_error:
            # Progress is advisory; the export continues and saves its outcome.
            record_caught_exception(
                "reports",
                "exports.progress_save_failed",
                "An engagement export's progress could not be saved.",
                caught_error,
                stage="exports",
            )

    @staticmethod
    async def _stop(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            os.killpg(process.pid, 15)
        except ProcessLookupError:
            # diagnostic-expected: the helper already exited.
            return
        try:
            await asyncio.wait_for(process.wait(), HELPER_STOP_SECONDS)
        except asyncio.TimeoutError:
            # diagnostic-expected: a helper that ignores TERM is killed.
            try:
                os.killpg(process.pid, 9)
            except ProcessLookupError:
                # diagnostic-expected: it exited just now.
                return
            await process.wait()


__all__ = [
    "EngagementExportService",
    "ExportUnavailable",
]
