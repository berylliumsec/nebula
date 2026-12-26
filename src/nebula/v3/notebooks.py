"""Project notebook documents and persistent, mode-bound Jupyter workers."""

from __future__ import annotations

from .async_utils import MaybeAsync

from .async_utils import call_async, finish_cleanup

from .async_utils import resolve_workspace

import asyncio
import builtins
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterator
from uuid import NAMESPACE_URL, uuid4, uuid5

from .automation_runtime import AutomationRuntimeManager, ContainerRuntimeSession
from .diagnostics import create_diagnostic_task, record_caught_exception
from .domain import AutomationProjectPolicy, ChatSession, Engagement, NotebookRun
from .notebook_file_index import FileIndexUnavailable, list_indexed_notebooks
from .project_reads import active_notebook_runs
from .storage import ConflictError, NebulaStore, NotFoundError, revise_latest


MAX_NOTEBOOK_BYTES = 20_000_000
MAX_SOURCE_BYTES = 1_000_000
MAX_WARM_KERNELS = 4
RUN_EVENT_PAGE = 1000
CELL_OUTCOME_UNKNOWN = (
    "Nebula lost its connection to the kernel while this cell ran. The cell may "
    "have finished or had effects; its outcome is unknown. The next cell starts a "
    "new kernel without earlier variables."
)
CELL_ENDED_BY_RESTART = (
    "The kernel was restarted while this cell ran, which ended the cell. "
    "It may already have had effects."
)
CELL_NOT_STARTED = "The kernel was restarted before this cell ran."
CELL_END_UNCONFIRMED = (
    "The kernel was restarted while this cell ran, but it did not confirm that "
    "the cell ended, so Nebula stopped its worker. The cell may already have had "
    "effects and may still be running."
)
WORKER_REPLY_SECONDS = 30
# A worker stops its kernel between acknowledging a shutdown and exiting.
WORKER_EXIT_SECONDS = 10
# How often the newest frame of output that redraws itself is stored.
FRAME_STORE_SECONDS = 1.0
NOTEBOOK_LIST_CACHE_SECONDS = 10
PACKAGE_NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
PACKAGE_REQUIREMENT_PATTERN = (
    rf"(?P<name>{PACKAGE_NAME_PATTERN})(?:\[[A-Za-z0-9,._-]+\])?"
    r"(?:(?:==)(?P<version>[A-Za-z0-9._+-]+))?"
)
PACKAGE_METADATA_SCRIPT = """
import importlib.metadata as metadata
import json
import sys
try:
    package = metadata.distribution(sys.argv[1])
except metadata.PackageNotFoundError:
    print(json.dumps({"installed": False, "version": None}))
else:
    print(json.dumps({"installed": True, "version": package.version}))
"""


class NotebookError(ValueError):
    status_code = 422


def _source_worker() -> Path:
    """The worker of a source checkout or of a release built from one."""

    return Path(__file__).resolve().parents[3] / "packaging" / "notebook" / "worker.py"


def _runtime_manifest(resource: Path) -> tuple[dict[str, Any], str]:
    try:
        data = (resource / "nebula-notebook-runtime.json").read_bytes()
        manifest = json.loads(data)
        if manifest["schema"] != 1:
            raise ValueError("invalid notebook runtime manifest")
    except (OSError, ValueError, KeyError) as exc:
        raise NotebookRuntimeUnavailable(
            "bundled notebook runtime manifest is invalid"
        ) from exc
    return manifest, _digest(data)[:32]


def _environment_complete(environment: Path) -> bool:
    """Whether ``venv --system-site-packages`` finished building here.

    Python writes the setting as false, installs pip, and only then sets it to
    true. A build that was cut short keeps false and never sees Jupyter, so it
    is built again in place, which keeps installed packages.
    """

    try:
        text = (environment / "pyvenv.cfg").read_text(encoding="utf-8")
    except FileNotFoundError:
        # diagnostic-expected: this project has no notebook environment yet.
        return False
    return bool(re.search(r"(?mi)^include-system-site-packages\s*=\s*true\s*$", text))


class NotebookConflict(NotebookError):
    status_code = 409


class NotebookPermissionRequired(NotebookError):
    status_code = 403


class NotebookRuntimeUnavailable(NotebookError):
    status_code = 503


class NotebookOutcomeUnknown(NotebookRuntimeUnavailable):
    """The connection to the kernel ended after it was given a cell."""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cell_source(cell: dict[str, Any]) -> str:
    source = cell.get("source", "")
    return "".join(source) if isinstance(source, list) else str(source)


def _source_hash(source: str) -> str:
    return _digest(source.encode("utf-8"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CellOutputs:
    """What a cell currently shows: its output events applied in order.

    Clearing and redrawing replace earlier output here, and what could never be
    saved is counted instead of kept, so a long cell holds bounded memory.
    """

    def __init__(self) -> None:
        self.outputs: list[dict[str, Any]] = []
        self.omitted = 0
        self.execution_count: int | None = None
        self._sizes: list[int] = []
        self._display_ids: list[str | None] = []
        self._size = 0
        self._clear_next = False

    def _clear(self) -> None:
        self.outputs.clear()
        self._sizes.clear()
        self._display_ids.clear()
        self._size = self.omitted = 0
        self._clear_next = False

    def apply(self, event: dict[str, Any]) -> None:
        kind = event.get("kind")
        content = event.get("content", {})
        if kind == "clear_output":
            if content.get("wait"):
                self._clear_next = True
            else:
                self._clear()
            return
        display_id = _display_id(event)
        if kind == "update_display_data":
            # A display of another cell is not in this cell's output.
            for index, known in enumerate(self._display_ids):
                if known is not None and known == display_id:
                    self._replace(
                        index,
                        {
                            **self.outputs[index],
                            "data": content.get("data", {}),
                            "metadata": content.get("metadata", {}),
                        },
                    )
            return
        if kind == "stream":
            output = {
                "output_type": "stream",
                "name": content.get("name", "stdout"),
                "text": content.get("text", ""),
            }
        elif kind in {"execute_result", "display_data"}:
            output = {
                "output_type": kind,
                "data": content.get("data", {}),
                "metadata": content.get("metadata", {}),
            }
            if kind == "execute_result":
                self.execution_count = content.get("execution_count")
                output["execution_count"] = self.execution_count
        elif kind == "error":
            output = {
                "output_type": "error",
                "ename": content.get("ename", "Error"),
                "evalue": content.get("evalue", ""),
                "traceback": content.get("traceback", []),
            }
        else:
            return
        if self._clear_next:
            self._clear()
        size = _output_size(output)
        if self._size + size > MAX_NOTEBOOK_BYTES:
            self.omitted += 1
            return
        self.outputs.append(output)
        self._sizes.append(size)
        self._display_ids.append(display_id)
        self._size += size

    def _replace(self, index: int, output: dict[str, Any]) -> None:
        size = _output_size(output)
        if self._size - self._sizes[index] + size > MAX_NOTEBOOK_BYTES:
            output = {
                **output,
                "data": {"text/plain": "[Output too large to keep]"},
                "metadata": {},
            }
            size = _output_size(output)
        self._size += size - self._sizes[index]
        self.outputs[index] = output
        self._sizes[index] = size

    def within(self, budget: int) -> list[dict[str, Any]]:
        """The outputs that fit ``budget`` bytes, with a note for the others."""

        if not self.omitted and self._size <= budget:
            return list(self.outputs)
        budget -= _output_size(_omitted_note(len(self.outputs) + self.omitted))
        kept: list[dict[str, Any]] = []
        for output, size in zip(self.outputs, self._sizes, strict=True):
            if size <= budget:
                kept.append(output)
                budget -= size
        omitted = len(self.outputs) - len(kept) + self.omitted
        return [*kept, _omitted_note(omitted)] if omitted else kept


class RunOutputLedger:
    """Stores a run's output events, without every frame a cell redraws.

    Display updates and what follows a clear replace each other within moments.
    Only the newest such frame is held and stored; everything else is stored at
    once. Replaying the stored events gives the same output.
    """

    def __init__(self, store: NebulaStore, run_id: str) -> None:
        self._store = store
        self._run_id = run_id
        self._lock = asyncio.Lock()
        self._held: list[tuple[dict[str, Any], int]] = []
        self._cleared = False
        # A held clear that acts only when the next output arrives.
        self._waiting: tuple[dict[str, Any], int] | None = None
        self._stored_at = float("-inf")
        self._timer: asyncio.Task[None] | None = None

    async def add(self, event: dict[str, Any]) -> None:
        async with self._lock:
            if not self._hold(event):
                # A held update changes only displays of its own ID, so other
                # output, such as printed text, may be stored before it.
                display_id = _display_id(event)
                if any(_display_id(held) == display_id for held, _ in self._held):
                    await self._flush()
                await self._append(event)
                return
            if (
                self._remaining() <= 0
                or sum(size for _, size in self._held) > MAX_NOTEBOOK_BYTES
            ):
                await self._flush()
            elif self._timer is None or self._timer.done():
                self._timer = create_diagnostic_task(
                    self._flush_later(),
                    feature="runtime",
                    event_code="runtime.notebook.frame_unsaved",
                    failure_message="A notebook output frame could not be stored yet.",
                    name="nebula-notebook-frame",
                )

    async def close(self) -> None:
        """Store the last frame."""

        async with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            await self._flush()

    def _hold(self, event: dict[str, Any]) -> bool:
        kind = event.get("kind")
        content = event.get("content", {})
        entry = (event, len(json.dumps(event, ensure_ascii=False)))
        if kind == "update_display_data":
            display_id = _display_id(event)
            self._held = [
                held
                for held in self._held
                if held[0].get("kind") != kind or _display_id(held[0]) != display_id
            ]
        elif kind == "clear_output" and content.get("wait"):
            if self._waiting is not None:
                return True
            self._waiting = entry
            self._cleared = True
        elif kind == "clear_output":
            self._held = []
            self._waiting = None
            self._cleared = True
        elif self._waiting is not None:
            self._held = [self._waiting]
            self._waiting = None
        elif not self._cleared:
            return False
        self._held.append(entry)
        return True

    def _remaining(self) -> float:
        elapsed = asyncio.get_running_loop().time() - self._stored_at
        return FRAME_STORE_SECONDS - elapsed

    async def _flush_later(self) -> None:
        await asyncio.sleep(self._remaining())
        async with self._lock:
            await self._flush()

    async def _flush(self) -> None:
        if not self._held:
            return
        self._cleared = False
        self._waiting = None
        while self._held:
            await self._append(self._held[0][0])
            self._held.pop(0)
        self._stored_at = asyncio.get_running_loop().time()

    async def _append(self, event: dict[str, Any]) -> None:
        await self._store.append_event(self._run_id, "notebook.output", event)


def _display_id(event: dict[str, Any]) -> str | None:
    return (event.get("content", {}).get("transient") or {}).get("display_id")


def _output_size(output: dict[str, Any]) -> int:
    """Bytes this output takes in a saved notebook, indentation included."""

    text = json.dumps(output, ensure_ascii=False, indent=1)
    return len(text.encode("utf-8")) + 4 * (text.count("\n") + 1) + 2


def _document_bytes(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


def _omitted_note(count: int) -> dict[str, Any]:
    outputs = "1 output" if count == 1 else f"{count} outputs"
    return {
        "output_type": "stream",
        "name": "stderr",
        "text": f"[{outputs} of this cell not saved: the notebook reached its 20 MB limit]",
    }


class NotebookDocumentStore:
    def __init__(self, workspace_resolver: (MaybeAsync[[str], Path])) -> None:
        self.workspace_resolver = workspace_resolver
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def path(self, engagement_id: str, relative_path: str) -> Path:
        relative = PurePosixPath(relative_path)
        if (
            not relative_path
            or relative.is_absolute()
            or relative.suffix.lower() != ".ipynb"
            or any(part in {"", ".", ".."} for part in relative.parts)
            or "\\" in relative_path
            or "\x00" in relative_path
        ):
            raise NotebookError("choose a project-relative .ipynb path")
        root = (
            (await resolve_workspace(self.workspace_resolver, engagement_id))
            .expanduser()
            .resolve(strict=True)
        )
        # The checked path is the one returned: a link inside the workspace is
        # followed here once, so a save reaches the linked notebook even if the
        # link is pointed elsewhere after this check.
        resolved = root.joinpath(*relative.parts).resolve(strict=False)
        if not resolved.is_relative_to(root):
            raise NotebookError("notebook path escapes the project workspace")
        return resolved

    def lock(self, engagement_id: str, relative_path: str) -> asyncio.Lock:
        return self._locks.setdefault((engagement_id, relative_path), asyncio.Lock())

    async def list(self, engagement_id: str) -> list[dict[str, Any]]:
        root = (
            (await resolve_workspace(self.workspace_resolver, engagement_id))
            .expanduser()
            .resolve(strict=True)
        )
        # A linked workspace can hold a very large tree.
        return await asyncio.to_thread(self.scan, root)

    @staticmethod
    def scan(root: Path) -> builtins.list[dict[str, Any]]:
        """Walk the workspace for notebooks; blocking, so never on the event loop."""

        entries: list[dict[str, Any]] = []
        for candidate in root.rglob("*.ipynb"):
            if len(entries) >= 1000:
                break
            if candidate.is_symlink() or not candidate.is_file():
                continue
            if not candidate.resolve(strict=True).is_relative_to(root):
                continue
            info = candidate.stat()
            entries.append(
                {
                    "path": candidate.relative_to(root).as_posix(),
                    "size": info.st_size,
                    "modified_at": datetime.fromtimestamp(
                        info.st_mtime, timezone.utc
                    ).isoformat(),
                }
            )
        return sorted(entries, key=lambda entry: entry["path"].lower())

    async def read(self, engagement_id: str, relative_path: str) -> dict[str, Any]:
        path = await self.path(engagement_id, relative_path)
        try:
            data = path.read_bytes()
        except FileNotFoundError as exc:
            raise NotebookError(
                "notebook was moved or deleted; choose another file"
            ) from exc
        if len(data) > MAX_NOTEBOOK_BYTES:
            raise NotebookError("notebook exceeds the 20 MB editor limit")
        try:
            document = json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise NotebookError("notebook is not valid UTF-8 JSON") from exc
        if (
            not isinstance(document, dict)
            or not isinstance(document.get("cells"), list)
            or document.get("nbformat") != 4
        ):
            raise NotebookError("notebook must use Jupyter nbformat 4")
        used_ids = {
            cell.get("id")
            for cell in document["cells"]
            if isinstance(cell, dict)
            and isinstance(cell.get("id"), str)
            and cell.get("id")
        }
        seen_ids: set[str] = set()
        for index, cell in enumerate(document["cells"]):
            if not isinstance(cell, dict):
                raise NotebookError("notebook cells must be objects")
            cell_id = cell.get("id")
            if not isinstance(cell_id, str) or not cell_id or cell_id in seen_ids:
                # Older nbformat 4 files have no cell IDs. Supply stable IDs for
                # display without changing the workspace file on a read. A save
                # writes them alongside the requested change.
                seed = f"{relative_path}:{index}:{_source_hash(_cell_source(cell))}"
                suffix = 0
                while True:
                    generated = uuid5(NAMESPACE_URL, f"{seed}:{suffix}").hex
                    if generated not in used_ids:
                        break
                    suffix += 1
                cell["id"] = generated
                used_ids.add(generated)
                cell_id = generated
            seen_ids.add(cell_id)
        return {
            "path": relative_path,
            "revision": _digest(data),
            "cell_revisions": {
                cell["id"]: _source_hash(_cell_source(cell))
                for cell in document["cells"]
            },
            "document": document,
        }

    async def create(self, engagement_id: str, relative_path: str) -> dict[str, Any]:
        async with self.lock(engagement_id, relative_path):
            path = await self.path(engagement_id, relative_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            (await self.path(engagement_id, relative_path))
            if path.exists():
                raise NotebookConflict("notebook already exists; open it instead")
            document = {
                "cells": [],
                "metadata": {
                    "kernelspec": {
                        "display_name": "Python 3",
                        "language": "python",
                        "name": "python3",
                    },
                    "language_info": {"name": "python"},
                },
                "nbformat": 4,
                "nbformat_minor": 5,
            }
            self._atomic_write(path, document)
            return await self.read(engagement_id, relative_path)

    async def upsert_cell(
        self,
        engagement_id: str,
        relative_path: str,
        *,
        cell_id: str | None,
        source: str,
        expected_revision: str | None,
        expected_source_hash: str | None,
        cell_type: str = "code",
    ) -> dict[str, Any]:
        if cell_type not in {"code", "markdown"}:
            raise NotebookError("cell type must be code or markdown")
        if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise NotebookError("cell source exceeds 1 MB")
        async with self.lock(engagement_id, relative_path):
            current = await self.read(engagement_id, relative_path)
            document = current["document"]
            cells = document["cells"]
            target = next((cell for cell in cells if cell.get("id") == cell_id), None)
            if target is None:
                if cell_id is not None:
                    raise NotebookConflict("cell was deleted; reload the notebook")
                if expected_revision != current["revision"]:
                    raise NotebookConflict(
                        "notebook changed; reload before adding a cell"
                    )
                cell_id = uuid4().hex
                target = {
                    "id": cell_id,
                    "cell_type": cell_type,
                    "metadata": {},
                    "source": source,
                }
                if cell_type == "code":
                    target.update({"execution_count": None, "outputs": []})
                cells.append(target)
            else:
                if expected_source_hash != _source_hash(_cell_source(target)):
                    raise NotebookConflict(
                        "cell changed elsewhere; review it before saving"
                    )
                source_changed = _cell_source(target) != source
                target["source"] = source
                if target.get("cell_type") != cell_type:
                    target["cell_type"] = cell_type
                    target["outputs"] = [] if cell_type == "code" else None
                    target.pop("execution_count", None)
                    if cell_type == "markdown":
                        target.pop("outputs", None)
                elif source_changed and cell_type == "code":
                    target["outputs"] = []
                    target["execution_count"] = None
            self._atomic_write(
                (await self.path(engagement_id, relative_path)), document
            )
            result = await self.read(engagement_id, relative_path)
            result["cell_id"] = cell_id
            return result

    async def save_outputs(self, run: NotebookRun, outputs: CellOutputs) -> None:
        async with self.lock(run.engagement_id, run.notebook_path):
            current = await self.read(run.engagement_id, run.notebook_path)
            cell = next(
                (
                    item
                    for item in current["document"]["cells"]
                    if item.get("id") == run.cell_id
                ),
                None,
            )
            if cell is None or _source_hash(_cell_source(cell)) != run.source_hash:
                return
            if outputs.execution_count is not None:
                cell["execution_count"] = outputs.execution_count
            cell["outputs"] = []
            without = len(_document_bytes(current["document"]))
            cell["outputs"] = outputs.within(MAX_NOTEBOOK_BYTES - without)
            self._atomic_write(
                (await self.path(run.engagement_id, run.notebook_path)),
                current["document"],
            )

    @staticmethod
    def _atomic_write(path: Path, document: dict[str, Any]) -> None:
        data = _document_bytes(document)
        if len(data) > MAX_NOTEBOOK_BYTES:
            raise NotebookError("notebook exceeds the 20 MB editor limit")
        descriptor, temporary = tempfile.mkstemp(
            prefix=".nebula-notebook-", dir=path.parent
        )
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(data)
                output.flush()
                # Saving replaces the inode, so carry the permission bits over.
                with suppress(FileNotFoundError):
                    mode = path.stat(follow_symlinks=False).st_mode
                    os.fchmod(output.fileno(), mode & 0o777)
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class NotebookWorkerConnection:
    def __init__(
        self,
        process: asyncio.subprocess.Process,
        on_event: (MaybeAsync[[str, dict[str, Any]], None]),
        *,
        mode: str,
        policy_revision: int,
        workspace_path: Path | None = None,
    ) -> None:
        self.process = process
        self.on_event = on_event
        self.mode = mode
        self.policy_revision = policy_revision
        self.workspace_path = workspace_path
        self.instance_id = uuid4().hex
        self.generation = 1
        self.restart_uncertain = False
        self.ready: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.runs: dict[str, asyncio.Future[str]] = {}
        self.requests: dict[str, asyncio.Future[None]] = {}
        self.active_run: str | None = None
        self.last_used = asyncio.get_running_loop().time()
        self.reader = create_diagnostic_task(
            self._read(),
            feature="runtime",
            event_code="runtime.notebook.worker_reader",
            failure_message="A notebook worker reader stopped unexpectedly.",
            name="nebula-notebook-worker-reader",
        )

    @property
    def dead(self) -> bool:
        """Whether the process ended or nothing reads its replies any more."""

        return self.process.returncode is not None or self.reader.done()

    async def _read(self) -> None:
        assert self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                if len(line) > 2_100_000:
                    raise NotebookRuntimeUnavailable(
                        "Jupyter worker sent an oversized frame"
                    )
                frame = json.loads(line)
                kind = frame.get("type")
                if kind == "ready":
                    if not self.ready.done():
                        self.ready.set_result(str(frame.get("python", "Python")))
                elif kind == "event":
                    (
                        await call_async(
                            self.on_event,
                            str(frame.get("run_id")),
                            frame.get("event", {}),
                        )
                    )
                elif kind == "result":
                    run_id = str(frame.get("run_id"))
                    run_future = self.runs.pop(run_id, None)
                    self.active_run = None
                    if run_future is not None and not run_future.done():
                        run_future.set_result(str(frame.get("status", "failed")))
                elif kind in {"ack", "error"}:
                    request_id = frame.get("id")
                    request_future = self.requests.pop(str(request_id), None)
                    if request_future is not None and not request_future.done():
                        if kind == "error":
                            request_future.set_exception(
                                NotebookRuntimeUnavailable(
                                    str(frame.get("detail", "worker error"))
                                )
                            )
                        else:
                            request_future.set_result(None)
        except Exception as exc:
            record_caught_exception(
                "runtime",
                "runtime.notebook.worker_read_failed",
                "A notebook worker reader failed.",
                exc,
                stage="notebook-worker",
            )
            failure = (
                exc
                if isinstance(exc, NotebookRuntimeUnavailable)
                else NotebookRuntimeUnavailable(
                    "Jupyter worker failed; restart the kernel and retry"
                )
            )
        else:
            failure = NotebookRuntimeUnavailable(
                "Jupyter worker disconnected; restart the kernel"
            )
        if not self.ready.done():
            self.ready.set_exception(failure)
        for run_future in list(self.runs.values()):
            if not run_future.done():
                run_future.set_exception(NotebookOutcomeUnknown(CELL_OUTCOME_UNKNOWN))
        for request_future in list(self.requests.values()):
            if not request_future.done():
                request_future.set_exception(failure)

    async def send(self, frame: dict[str, Any]) -> None:
        if self.dead or self.process.stdin is None:
            raise NotebookRuntimeUnavailable("Jupyter worker stopped; retry the cell")
        self.process.stdin.write(
            (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
        )
        await self.process.stdin.drain()
        self.last_used = asyncio.get_running_loop().time()

    async def execute(self, run_id: str, code: str) -> str:
        if self.restart_uncertain:
            raise NotebookConflict(
                "kernel restart is unconfirmed; retry after it is replaced"
            )
        if self.active_run is not None:
            raise NotebookConflict("kernel is busy; wait for the current cell")
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.runs[run_id] = future
        self.active_run = run_id
        try:
            await self.send({"op": "run", "run_id": run_id, "code": code})
            return await future
        except (BrokenPipeError, ConnectionResetError) as exc:
            # The worker may have read the cell before its pipe closed.
            raise NotebookOutcomeUnknown(CELL_OUTCOME_UNKNOWN) from exc
        finally:
            self.active_run = None
            self.runs.pop(run_id, None)

    async def command(self, operation: str, **options: Any) -> None:
        request_id = uuid4().hex
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.requests[request_id] = future
        try:
            await self.send({"op": operation, "id": request_id, **options})
            await asyncio.wait_for(future, timeout=WORKER_REPLY_SECONDS)
        finally:
            self.requests.pop(request_id, None)

    async def close(self, *, unresponsive: bool = False) -> bool:
        """Stop the worker; whether it confirmed that its kernel is gone.

        A worker exits by itself only after it stopped its kernel. A signal
        ends the worker alone and can leave the kernel running.
        """

        if self.process.returncode is None:
            try:
                if unresponsive:
                    # It has just not answered; it may still see this.
                    if self.process.stdin is not None:
                        self.process.stdin.close()
                    await asyncio.wait_for(self.process.wait(), WORKER_EXIT_SECONDS)
                elif self.reader.done():
                    # Nobody hears an acknowledgement. The worker stops its
                    # kernel and exits when its input closes.
                    await asyncio.wait_for(self.process.communicate(), timeout=10)
                else:
                    await self.command("shutdown")
                    await asyncio.wait_for(self.process.wait(), WORKER_EXIT_SECONDS)
            except (NotebookRuntimeUnavailable, asyncio.TimeoutError, BrokenPipeError):
                # diagnostic-expected: force-stop an unresponsive worker during cleanup.
                pass
            if self.process.returncode is None:
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=5)
            except asyncio.TimeoutError:
                # diagnostic-expected: a stuck worker is killed after the shutdown deadline.
                self.process.kill()
                await self.process.wait()
        if not self.reader.done():
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        # A cancelled reader leaves a cell it still waited for without an answer.
        for run_future in list(self.runs.values()):
            if not run_future.done():
                run_future.set_exception(NotebookOutcomeUnknown(CELL_OUTCOME_UNKNOWN))
        return self.process.returncode == 0


class NotebookService:
    def __init__(
        self,
        *,
        store: NebulaStore,
        workspace_resolver: (MaybeAsync[[str], Path]),
        automation_runtime: AutomationRuntimeManager | None,
        data_root: Path,
    ) -> None:
        self.store = store
        self.documents = NotebookDocumentStore(workspace_resolver)
        self.automation_runtime = automation_runtime
        self.data_root = data_root.expanduser().resolve()
        self.workers: dict[tuple[str, str], NotebookWorkerConnection] = {}
        self._worker_lock = asyncio.Lock()
        self._queues: dict[tuple[str, str], asyncio.Queue[tuple[str, str]]] = {}
        self._drains: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._output_events: dict[str, CellOutputs] = {}
        self._interrupted_runs: set[str] = set()
        self._ledgers: dict[str, RunOutputLedger] = {}
        # Cells a confirmed restart ends. The result says what is known about
        # that end, once the kernel is gone or did not confirm it.
        self._restart_ended: dict[str, asyncio.Future[str]] = {}
        self._run_done: dict[str, asyncio.Event] = {}
        self._sessions: dict[str, tuple[str, int]] = {}
        self._mode_changes: set[str] = set()
        self._list_locks: dict[str, asyncio.Lock] = {}
        self._list_cache: dict[
            str, tuple[int, float, builtins.list[dict[str, Any]]]
        ] = {}
        self._index_errors: dict[str, str] = {}
        self._index_warnings: dict[str, str] = {}
        self._created_notebooks: dict[str, set[str]] = {}
        self._restarting: set[tuple[str, str]] = set()
        self._package_changes: set[str] = set()

    async def startup(self) -> None:
        for run in await self.store.find_entities(NotebookRun, {}, limit=None):
            if run.status in {"queued", "running"}:
                (
                    await self.store.update(
                        NotebookRun,
                        run.id,
                        {
                            "status": "interrupted",
                            "detail": "Core restarted; run the cell again",
                            "completed_at": _now(),
                        },
                        expected_revision=run.revision,
                    )
                )
                (
                    await self.store.append_event(
                        run.id,
                        "notebook.completed",
                        {"status": "interrupted", "detail": "Core restarted"},
                    )
                )

    async def active_runs(self, engagement_id: str) -> list[NotebookRun]:
        return await active_notebook_runs(self.store, engagement_id)

    @asynccontextmanager
    async def guard_workspace_relink(self, engagement_id: str) -> AsyncIterator[None]:
        """Serialize notebook run admission and worker startup with a relink."""

        async with self._worker_lock:
            try:
                yield
            finally:
                self._list_cache.pop(engagement_id, None)
                self._created_notebooks.pop(engagement_id, None)
                self._index_errors.pop(engagement_id, None)
                self._index_warnings.pop(engagement_id, None)

    async def prepare_policy_change(self, engagement_id: str, next_mode: str) -> bool:
        async with self._worker_lock:
            if engagement_id in self._mode_changes:
                raise NotebookConflict("Project mode is changing; retry in a moment")
            if engagement_id in self._package_changes:
                raise NotebookConflict(
                    "Project packages are changing; wait before changing mode"
                )
            if (await self.policy(engagement_id)).execution_mode == next_mode:
                return False
            if await self.active_runs(engagement_id):
                raise NotebookConflict(
                    "A notebook cell is running or queued; interrupt it before changing project mode"
                )
            affected = [
                (key, worker)
                for key, worker in self.workers.items()
                if key[0] == engagement_id
            ]
            if any(worker.active_run for _, worker in affected):
                raise NotebookConflict(
                    "A notebook cell is running; interrupt it before changing project mode"
                )
            self._mode_changes.add(engagement_id)
            try:
                for key, worker in affected:
                    await worker.close()
                    self.workers.pop(key, None)
                session = self._sessions.pop(engagement_id, None)
                if session is not None and self.automation_runtime is not None:
                    await self.automation_runtime.close_session(session[0])
            except BaseException:
                self._mode_changes.discard(engagement_id)
                raise
            return True

    def finish_policy_change(self, engagement_id: str) -> None:
        self._mode_changes.discard(engagement_id)

    async def policy(self, engagement_id: str) -> AutomationProjectPolicy:
        if self.automation_runtime is None:
            raise NotebookRuntimeUnavailable("project command runtime is unavailable")
        return await self.automation_runtime.project_policy(engagement_id)

    async def status(self, engagement_id: str) -> dict[str, Any]:
        policy = await self.policy(engagement_id)
        return {
            "project_id": engagement_id,
            "execution_mode": policy.execution_mode,
            "host_access_acknowledged": policy.host_access_acknowledged,
            "consent_required": policy.execution_mode == "host"
            and not policy.host_access_acknowledged,
            "runtime_ready": self.automation_runtime is not None,
        }

    async def list(self, engagement_id: str) -> list[dict[str, Any]]:
        (await self.store.get(Engagement, engagement_id))
        return await self.documents.list(engagement_id)

    async def file_index_status(self, engagement_id: str) -> dict[str, Any]:
        engagement = await self.store.get(Engagement, engagement_id)
        path = engagement.metadata.get("notebook_file_index")
        return {
            "project_revision": engagement.revision,
            "path": path if isinstance(path, str) else None,
            "state": "fallback"
            if path and engagement_id in self._index_errors
            else (
                "partial"
                if path and engagement_id in self._index_warnings
                else ("connected" if path else "none")
            ),
            "detail": self._index_errors.get(engagement_id)
            or self._index_warnings.get(engagement_id),
        }

    async def set_file_index(
        self,
        engagement_id: str,
        path: str | None,
        *,
        expected_project_revision: int | None = None,
    ) -> dict[str, Any]:
        engagement = await self.store.get(Engagement, engagement_id)
        if (
            expected_project_revision is not None
            and engagement.revision != expected_project_revision
        ):
            raise ConflictError("Project changed; read its file-index status again")
        if path is not None:
            listing = await asyncio.to_thread(
                list_indexed_notebooks,
                path,
                (
                    await resolve_workspace(
                        self.documents.workspace_resolver, engagement_id
                    )
                ),
            )
        metadata = dict(engagement.metadata)
        if path is None:
            metadata.pop("notebook_file_index", None)
        else:
            metadata["notebook_file_index"] = str(
                Path(path).expanduser().resolve(strict=True)
            )
        (
            await self.store.update(
                Engagement,
                engagement_id,
                {"metadata": metadata},
                expected_revision=engagement.revision,
            )
        )
        self._list_cache.pop(engagement_id, None)
        self._index_errors.pop(engagement_id, None)
        if path is not None and listing.warning:
            self._index_warnings[engagement_id] = listing.warning
        else:
            self._index_warnings.pop(engagement_id, None)
        return await self.file_index_status(engagement_id)

    async def list_async(
        self, engagement_id: str, *, refresh: bool = False
    ) -> builtins.list[dict[str, Any]]:
        async with self._list_locks.setdefault(engagement_id, asyncio.Lock()):
            engagement = await self.store.get(Engagement, engagement_id)
            cached = self._list_cache.get(engagement_id)
            if (
                not refresh
                and cached
                and cached[0] == engagement.revision
                and cached[1] > time.monotonic()
            ):
                return cached[2]
            index_path = engagement.metadata.get("notebook_file_index")
            if isinstance(index_path, str):
                try:
                    listing = await asyncio.to_thread(
                        list_indexed_notebooks,
                        index_path,
                        (
                            await resolve_workspace(
                                self.documents.workspace_resolver, engagement_id
                            )
                        ),
                    )
                    self._index_errors.pop(engagement_id, None)
                    if listing.warning:
                        self._index_warnings[engagement_id] = listing.warning
                    else:
                        self._index_warnings.pop(engagement_id, None)
                    if listing.entries or not listing.warning:
                        entries = listing.entries
                        indexed = {str(item["path"]) for item in entries}
                        created = self._created_notebooks.get(engagement_id, set())
                        created.difference_update(indexed)
                        for path in sorted(created):
                            try:
                                candidate = await self.documents.path(
                                    engagement_id, path
                                )
                                info = candidate.stat()
                            except (OSError, NotebookError):
                                # diagnostic-expected: a recently created file may be moved before indexing.
                                created.discard(path)
                                continue
                            entries.append(
                                {
                                    "path": path,
                                    "size": info.st_size,
                                    "modified_at": datetime.fromtimestamp(
                                        info.st_mtime, timezone.utc
                                    ).isoformat(),
                                }
                            )
                        entries = sorted(
                            entries, key=lambda item: str(item["path"]).lower()
                        )[:1000]
                        self._list_cache[engagement_id] = (
                            engagement.revision,
                            time.monotonic() + NOTEBOOK_LIST_CACHE_SECONDS,
                            entries,
                        )
                        return entries
                    self._index_errors[engagement_id] = (
                        "The index is updating and has no notebooks; scanning the project folder."
                    )
                    self._index_warnings.pop(engagement_id, None)
                except (FileIndexUnavailable, OSError, ValueError) as exc:
                    # diagnostic-expected: index failure is visible in status and falls back to the workspace scan.
                    self._index_errors[engagement_id] = str(exc)
                    self._index_warnings.pop(engagement_id, None)
            # A linked workspace can contain a very large tree, so callers share
            # one walk.
            entries = await self.documents.list(engagement_id)
            self._list_cache[engagement_id] = (
                engagement.revision,
                time.monotonic() + NOTEBOOK_LIST_CACHE_SECONDS,
                entries,
            )
            return entries

    async def read(self, engagement_id: str, path: str) -> dict[str, Any]:
        (await self.store.get(Engagement, engagement_id))
        return await self.documents.read(engagement_id, path)

    async def current_revision(self, engagement_id: str, path: str) -> str | None:
        """The file's revision without parsing it; None if it cannot be read."""

        (await self.store.get(Engagement, engagement_id))
        file = await self.documents.path(engagement_id, path)
        try:
            return await asyncio.to_thread(lambda: _digest(file.read_bytes()))
        except OSError:
            # diagnostic-expected: the full read that follows reports the problem.
            return None

    async def create(self, engagement_id: str, path: str) -> dict[str, Any]:
        (await self.store.get(Engagement, engagement_id))
        result = await self.documents.create(engagement_id, path)
        self._created_notebooks.setdefault(engagement_id, set()).add(path)
        self._list_cache.pop(engagement_id, None)
        return result

    async def upsert_cell(
        self, engagement_id: str, path: str, **changes: Any
    ) -> dict[str, Any]:
        (await self.store.get(Engagement, engagement_id))
        return await self.documents.upsert_cell(engagement_id, path, **changes)

    async def pin(
        self, session_id: str, path: str | None, *, expected_revision: int
    ) -> ChatSession:
        session = await self.store.get(ChatSession, session_id)
        if path is not None:
            (await self.read(session.engagement_id, path))
        return await self.store.update(
            ChatSession,
            session_id,
            {"notebook_path": path},
            expected_revision=expected_revision,
        )

    async def run(
        self, run_id: str, *, engagement_id: str, after_sequence: int = 0
    ) -> dict[str, Any]:
        run = await self.store.get(NotebookRun, run_id)
        if run.engagement_id != engagement_id:
            raise NotebookError("run is outside the selected project")
        events = await self.store.replay_events(
            run_id, after_sequence=after_sequence, limit=RUN_EVENT_PAGE
        )
        next_sequence = events[-1].sequence if events else after_sequence
        has_more = len(events) == RUN_EVENT_PAGE and bool(
            await self.store.replay_events(
                run_id, after_sequence=next_sequence, limit=1
            )
        )
        return {
            "run": run.model_dump(mode="json"),
            "events": [event.model_dump(mode="json") for event in events],
            "next_sequence": next_sequence,
            "has_more": has_more,
        }

    async def recent_runs(
        self, engagement_id: str, path: str
    ) -> builtins.list[dict[str, Any]]:
        (await self.read(engagement_id, path))
        runs = await self.store.find_entities(
            NotebookRun,
            {"engagement_id": engagement_id, "notebook_path": path},
            newest_first=True,
            limit=20,
        )
        return [run.model_dump(mode="json") for run in runs]

    async def start_run(
        self,
        engagement_id: str,
        path: str,
        cell_id: str,
        *,
        expected_source_hash: str | None = None,
    ) -> NotebookRun:
        async with self._worker_lock:
            return await self._admit_run(
                engagement_id,
                path,
                cell_id,
                expected_source_hash=expected_source_hash,
            )

    async def _admit_run(
        self,
        engagement_id: str,
        path: str,
        cell_id: str,
        *,
        expected_source_hash: str | None = None,
    ) -> NotebookRun:
        if engagement_id in self._mode_changes:
            raise NotebookConflict(
                "Project mode is changing; retry the cell in a moment"
            )
        if engagement_id in self._package_changes:
            raise NotebookConflict(
                "Project packages are changing; retry the cell after installation"
            )
        if (engagement_id, path) in self._restarting:
            raise NotebookConflict(
                "Notebook kernel is restarting; retry the cell afterward"
            )
        policy = await self.policy(engagement_id)
        if policy.execution_mode == "host" and not policy.host_access_acknowledged:
            raise NotebookPermissionRequired(
                "Acknowledge host filesystem and network access in Project settings"
            )
        document = (await self.read(engagement_id, path))["document"]
        cell = next(
            (item for item in document["cells"] if item.get("id") == cell_id), None
        )
        if cell is None or cell.get("cell_type") != "code":
            raise NotebookError("choose a saved code cell")
        source = _cell_source(cell)
        source_hash = _source_hash(source)
        if expected_source_hash is not None and source_hash != expected_source_hash:
            raise NotebookConflict(
                "saved code cell changed; read its current source hash before executing"
            )
        run = await self.store.create(
            NotebookRun(
                engagement_id=engagement_id,
                notebook_path=path,
                cell_id=cell_id,
                source_hash=source_hash,
                execution_mode=policy.execution_mode,
            )
        )
        (
            await self.store.append_event(
                run.id, "notebook.queued", {"cell_id": cell_id, "path": path}
            )
        )
        key = (engagement_id, path)
        queue = self._queues.setdefault(key, asyncio.Queue())
        queue.put_nowait((run.id, source))
        self._run_done[run.id] = asyncio.Event()
        if key not in self._drains or self._drains[key].done():
            self._drains[key] = create_diagnostic_task(
                self._drain(key),
                feature="runtime",
                event_code="runtime.notebook.run_queue",
                failure_message="A notebook run queue stopped unexpectedly.",
                name=f"nebula-notebook-drain-{engagement_id}",
            )
        return run

    async def _drain(self, key: tuple[str, str]) -> None:
        queue = self._queues[key]
        while not queue.empty():
            run_id, source = await queue.get()
            try:
                # Read inside: a failed read must end this run, not the queue's
                # task with the run still queued.
                run = await self.store.get(NotebookRun, run_id)
                if run.status == "interrupted":
                    self._run_done[run_id].set()
                    queue.task_done()
                    continue
                worker = await self._worker(key[0], key[1])
                run = await self.store.get(NotebookRun, run_id)
                if run.status == "interrupted":
                    self._run_done[run_id].set()
                    queue.task_done()
                    continue
                current_policy = await self.policy(key[0])
                if current_policy.execution_mode != run.execution_mode:
                    raise NotebookConflict(
                        "project execution mode changed; run this cell again"
                    )
                # The operator can interrupt the still-queued cell while the
                # policy is read. The start is decided on the newest run, so
                # that interrupt is kept rather than overwritten as a failure.
                run = await revise_latest(
                    self.store,
                    NotebookRun,
                    run_id,
                    lambda latest: (
                        None
                        if latest.status == "interrupted"
                        else {"status": "running", "started_at": _now()}
                    ),
                )
                if run.status == "interrupted":
                    self._run_done[run_id].set()
                    queue.task_done()
                    continue
                (
                    await self.store.append_event(
                        run_id, "notebook.running", {"mode": run.execution_mode}
                    )
                )
                self._output_events[run_id] = CellOutputs()
                self._ledgers[run_id] = RunOutputLedger(self.store, run_id)
                if run_id in self._restart_ended:
                    # The restart came first; the new kernel must not get it.
                    status, detail = "interrupted", CELL_NOT_STARTED
                else:
                    status, detail = await self._execute(worker, run_id, source)
                    detail = await self._keep_outputs(run, detail)
            except Exception as exc:
                record_caught_exception(
                    "runtime",
                    "runtime.notebook.run_failed",
                    "A notebook cell failed before completion.",
                    exc,
                    stage="notebook-run",
                )
                status = "failed"
                detail = str(exc)[:2000]
                if isinstance(exc, NotebookOutcomeUnknown):
                    # Nothing hears this kernel any more, and the cell may still
                    # run in it.
                    await self._discard_dead_worker(key)
            finally:
                await self._close_ledger(run_id)
                self._output_events.pop(run_id, None)
                self._interrupted_runs.discard(run_id)
                self._restart_ended.pop(run_id, None)
            await self._save_outcome(
                run_id, {"status": status, "detail": detail, "completed_at": _now()}
            )
            self._run_done[run_id].set()
            queue.task_done()

    async def _execute(
        self, worker: NotebookWorkerConnection, run_id: str, source: str
    ) -> tuple[str, str]:
        try:
            status = await worker.execute(run_id, source)
        except NotebookOutcomeUnknown:
            if run_id not in self._restart_ended:
                raise
            # diagnostic-expected: the operator's restart stopped this worker.
            status = "interrupted"
        ended = self._restart_ended.get(run_id)
        if ended is not None and status == "interrupted":
            return status, await ended
        # Otherwise the cell reached its own result before the restart.
        if run_id in self._interrupted_runs:
            status = "interrupted"
        return status, ""

    async def _close_ledger(self, run_id: str) -> None:
        ledger = self._ledgers.pop(run_id, None)
        if ledger is None:
            return
        try:
            await ledger.close()
        except Exception as exc:
            # The notebook file has this output; only the replay lacks it.
            record_caught_exception(
                "runtime",
                "runtime.notebook.last_frame_unsaved",
                "A notebook cell's last output frame could not be stored.",
                exc,
                stage="notebook-run",
            )

    async def _keep_outputs(self, run: NotebookRun, detail: str) -> str:
        """Save a cell's output. Failing to does not change how the cell ended."""

        try:
            await self.documents.save_outputs(run, self._output_events[run.id])
        except Exception as exc:
            record_caught_exception(
                "runtime",
                "runtime.notebook.outputs_unsaved",
                "A notebook cell's output could not be saved in its notebook.",
                exc,
                stage="notebook-run",
            )
            unsaved = f"This cell's output could not be saved in the notebook: {exc}"
            return f"{detail} {unsaved}".strip()[:2000]
        return detail

    async def _save_outcome(self, run_id: str, outcome: dict[str, Any]) -> None:
        """Save how a cell ended, waiting out a database that does not answer.

        Nothing else can settle the run: unsaved, it would read as running and
        block kernel restarts and package installs until Core restarts.
        """

        reported = False
        while True:
            try:
                await revise_latest(
                    self.store, NotebookRun, run_id, lambda _latest: outcome
                )
                break
            except NotFoundError:
                # diagnostic-expected: the run was deleted with its project.
                return
            except Exception as exc:
                if not reported:
                    reported = True
                    record_caught_exception(
                        "runtime",
                        "runtime.notebook.outcome_unsaved",
                        "A notebook cell's result could not be saved yet; Core keeps trying.",
                        exc,
                        stage="notebook-run",
                    )
                await asyncio.sleep(1)
        try:
            await self.store.append_event(
                run_id,
                "notebook.completed",
                {"status": outcome["status"], "detail": outcome["detail"]},
            )
        except Exception as exc:
            # The saved run already carries the outcome; keep the queue going.
            record_caught_exception(
                "runtime",
                "runtime.notebook.completed_event_unsaved",
                "A notebook cell's completion event could not be saved.",
                exc,
                stage="notebook-run",
            )

    async def _discard_dead_worker(self, key: tuple[str, str]) -> None:
        async with self._worker_lock:
            worker = self.workers.get(key)
            if worker is None or not worker.dead:
                return
            self.workers.pop(key, None)
            try:
                await worker.close()
            except Exception as exc:
                record_caught_exception(
                    "runtime",
                    "runtime.notebook.worker_close_failed",
                    "A disconnected notebook worker could not be stopped.",
                    exc,
                    stage="notebook-worker",
                )

    async def _on_event(self, run_id: str, event: dict[str, Any]) -> None:
        if run_id not in self._output_events:
            return
        self._output_events[run_id].apply(event)
        if (ledger := self._ledgers.get(run_id)) is not None:
            await ledger.add(event)

    async def wait_run(
        self, run_id: str, *, engagement_id: str, timeout: float = 30
    ) -> dict[str, Any]:
        run = await self.store.get(NotebookRun, run_id)
        if run.engagement_id != engagement_id:
            raise NotebookError("run is outside the selected project")
        event = self._run_done.get(run_id)
        if event is not None and run.status in {"queued", "running"}:
            try:
                await asyncio.wait_for(event.wait(), timeout=min(timeout, 60))
            except asyncio.TimeoutError:
                # diagnostic-expected: wait is bounded; the run remains available for replay.
                pass
        return await self.run(run_id, engagement_id=engagement_id)

    async def _interrupt_queued(self, run_id: str, detail: str = "") -> bool:
        """Interrupt a cell that has not started; False if it has by now."""

        # The run queue can start this cell meanwhile; the interrupt is
        # decided on the newest run, which may by then be running.
        interrupted = False

        def interrupt_queued(latest: NotebookRun) -> dict[str, Any] | None:
            nonlocal interrupted
            interrupted = latest.status == "queued"
            if not interrupted:
                return None
            return {
                "status": "interrupted",
                "detail": detail,
                "completed_at": _now(),
            }

        await revise_latest(self.store, NotebookRun, run_id, interrupt_queued)
        if interrupted:
            await self.store.append_event(
                run_id,
                "notebook.completed",
                {"status": "interrupted", "detail": detail},
            )
        return interrupted

    async def interrupt(self, run_id: str, *, engagement_id: str) -> NotebookRun:
        run = await self.store.get(NotebookRun, run_id)
        if run.engagement_id != engagement_id:
            raise NotebookError("run is outside the selected project")
        if run.status == "queued":
            if await self._interrupt_queued(run_id):
                return await self.store.get(NotebookRun, run_id)
            run = await self.store.get(NotebookRun, run_id)
        if run.status == "running":
            self._interrupted_runs.add(run_id)
            worker = self.workers.get((engagement_id, run.notebook_path))
            if worker is not None:
                await worker.command("interrupt")
        return await self.store.get(NotebookRun, run_id)

    async def kernel_status(self, engagement_id: str, path: str) -> dict[str, Any]:
        (await self.read(engagement_id, path))
        key = (engagement_id, path)
        worker = self.workers.get(key)
        if worker is not None and worker.workspace_path != (
            await self._workspace_path(engagement_id)
        ):
            worker = None
        runs = [
            run.id
            for run in (await self.active_runs(engagement_id))
            if run.notebook_path == path
        ]
        if worker is None:
            state = "absent"
        elif worker.dead:
            state = "stopped"
        elif worker.restart_uncertain:
            state = "uncertain"
        elif key in self._restarting:
            state = "restarting"
        elif runs or worker.active_run:
            state = "busy"
        else:
            state = "idle"
        return {
            "path": path,
            "state": state,
            "instance_id": worker.instance_id if worker is not None else None,
            "generation": worker.generation if worker is not None else None,
            "active_run_id": worker.active_run if worker is not None else None,
            "pending_run_ids": runs[:20],
        }

    async def restart(
        self,
        engagement_id: str,
        path: str,
        *,
        expected_instance_id: str | None = None,
        expected_generation: int | None = None,
        end_running_cells: bool = False,
    ) -> dict[str, Any]:
        """Restart a kernel; ``end_running_cells`` also ends its cells first.

        Only an operator who confirmed that may pass it: a running cell can
        already have had effects.
        """

        (await self.read(engagement_id, path))
        ended: dict[str, asyncio.Future[str]] = {}
        try:
            result = await self._restart(
                (engagement_id, path),
                expected_instance_id,
                expected_generation,
                end_running_cells,
                ended,
            )
        finally:
            for outcome in ended.values():
                if not outcome.done():
                    outcome.set_result(CELL_END_UNCONFIRMED)
        if not ended:
            return result
        for run_id in ended:
            waited = await self.wait_run(run_id, engagement_id=engagement_id, timeout=5)
            if waited["run"]["status"] not in {"queued", "running"}:
                self._restart_ended.pop(run_id, None)
        return {**result, **(await self.kernel_status(engagement_id, path))}

    async def _end_cells(
        self, engagement_id: str, path: str, ended: dict[str, asyncio.Future[str]]
    ) -> None:
        """Stop queued cells and mark the running one, under the worker lock."""

        runs = [
            run
            for run in await self.active_runs(engagement_id)
            if run.notebook_path == path
        ]
        # Marked before anything is awaited, so none of them can start now.
        for run in runs:
            ended[run.id] = asyncio.get_running_loop().create_future()
            self._restart_ended[run.id] = ended[run.id]
        for run in runs:
            if run.status == "queued" and (
                await self._interrupt_queued(run.id, CELL_NOT_STARTED)
            ):
                self._restart_ended.pop(run.id, None)
                del ended[run.id]

    async def _restart(
        self,
        key: tuple[str, str],
        expected_instance_id: str | None,
        expected_generation: int | None,
        end_running_cells: bool,
        ended: dict[str, asyncio.Future[str]],
    ) -> dict[str, Any]:
        engagement_id, path = key
        async with self._worker_lock:
            if engagement_id in self._package_changes:
                raise NotebookConflict(
                    "Project packages are changing; wait before restarting the kernel"
                )
            worker = self.workers.get(key)
            if worker is None:
                if expected_instance_id is not None or expected_generation is not None:
                    raise NotebookConflict("kernel is absent; read its current status")
                return {
                    **(await self.kernel_status(engagement_id, path)),
                    "restarted": False,
                }
            if worker.workspace_path != (await self._workspace_path(engagement_id)):
                raise NotebookConflict(
                    "project workspace changed; read the current kernel status"
                )
            if (
                expected_instance_id is not None
                and worker.instance_id != expected_instance_id
            ) or (
                expected_generation is not None
                and worker.generation != expected_generation
            ):
                raise NotebookConflict(
                    "kernel identity changed; read its current status"
                )
            if worker.dead or worker.restart_uncertain:
                raise NotebookConflict("kernel is unavailable; read its current status")
            policy_changed = (
                worker.policy_revision != (await self.policy(engagement_id)).revision
            )
            if policy_changed and not end_running_cells:
                raise NotebookConflict(
                    "project execution policy changed; read its current status"
                )
            if end_running_cells:
                await self._end_cells(engagement_id, path, ended)
            elif worker.active_run or any(
                run.notebook_path == path
                for run in (await self.active_runs(engagement_id))
            ):
                raise NotebookConflict(
                    "cell is running or queued; interrupt it before restarting"
                )
            previous_generation = worker.generation
            kernel_gone = True
            self._restarting.add(key)
            try:
                if policy_changed:
                    # The next cell starts a kernel under the current policy.
                    kernel_gone = await worker.close()
                    self.workers.pop(key, None)
                elif end_running_cells:
                    await worker.command("restart", end_running=True)
                else:
                    await worker.command("restart")
            except Exception as exc:
                worker.restart_uncertain = True
                if not end_running_cells:
                    raise
                record_caught_exception(
                    "runtime",
                    "runtime.notebook.restart_unconfirmed",
                    "A notebook kernel did not confirm its restart; its worker was stopped.",
                    exc,
                    stage="notebook-worker",
                )
                kernel_gone = await worker.close(
                    unresponsive=isinstance(exc, asyncio.TimeoutError)
                )
                self.workers.pop(key, None)
            except BaseException:
                worker.restart_uncertain = True
                raise
            finally:
                self._restarting.discard(key)
            for outcome in ended.values():
                if not outcome.done():
                    outcome.set_result(
                        CELL_ENDED_BY_RESTART if kernel_gone else CELL_END_UNCONFIRMED
                    )
            worker.generation += 1
            return {
                **(await self.kernel_status(engagement_id, path)),
                "restarted": True,
                "previous_generation": previous_generation,
            }

    async def _worker(self, engagement_id: str, path: str) -> NotebookWorkerConnection:
        key = (engagement_id, path)
        async with self._worker_lock:
            policy = await self.policy(engagement_id)
            workspace_path = await self._workspace_path(engagement_id)
            existing = self.workers.get(key)
            if (
                existing is not None
                and existing.policy_revision == policy.revision
                and existing.workspace_path == workspace_path
                and not existing.dead
                and not existing.restart_uncertain
            ):
                return existing
            if existing is not None:
                if existing.active_run:
                    raise NotebookConflict(
                        "cell is running; interrupt it before changing project mode"
                    )
                await existing.close()
                self.workers.pop(key, None)
            if len(self.workers) >= MAX_WARM_KERNELS:
                idle = [
                    (other_key, other)
                    for other_key, other in self.workers.items()
                    if other.active_run is None
                ]
                if not idle:
                    raise NotebookRuntimeUnavailable(
                        "all notebook kernels are busy; retry when one finishes"
                    )
                evict_key, evict = min(idle, key=lambda item: item[1].last_used)
                await evict.close()
                self.workers.pop(evict_key, None)
            command = await self._worker_command(engagement_id, policy)
            if workspace_path != (await self._workspace_path(engagement_id)):
                raise NotebookConflict(
                    "project workspace changed while starting a kernel; retry the cell"
                )
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(workspace_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=2_100_000,
            )
            worker = NotebookWorkerConnection(
                process,
                self._on_event,
                mode=policy.execution_mode,
                policy_revision=policy.revision,
                workspace_path=workspace_path,
            )
            try:
                await asyncio.wait_for(worker.ready, timeout=45)
            except Exception as exc:
                await worker.close()
                raise NotebookRuntimeUnavailable(
                    f"Jupyter kernel could not start: {exc}"
                ) from exc
            self.workers[key] = worker
            return worker

    async def _workspace_path(self, engagement_id: str) -> Path:
        return (
            (await resolve_workspace(self.documents.workspace_resolver, engagement_id))
            .expanduser()
            .resolve(strict=True)
        )

    async def _worker_command(
        self, engagement_id: str, policy: AutomationProjectPolicy
    ) -> builtins.list[str]:
        if self.automation_runtime is None:
            raise NotebookRuntimeUnavailable("project runtime is unavailable")
        if policy.execution_mode == "host":
            await self.automation_runtime.memory_compute.reject_unsupported(
                "local",
                project_id=engagement_id,
                resource_kind="notebook_kernel",
                resource_id=engagement_id,
                detail="Host Notebook kernels need a protected memory-runner/v1 agent. Select Docker mode and a verified runner; the kernel will not start without memory enforcement.",
            )
            if not policy.host_access_acknowledged:
                raise NotebookPermissionRequired(
                    "Acknowledge host access in Project settings"
                )
            python, worker_script, _ = await self._host_environment(engagement_id)
            return [str(python), str(worker_script)]
        prior = self._sessions.get(engagement_id)
        if prior is not None and prior[1] != policy.revision:
            # The project's kernels share this container.
            if any(
                key[0] == engagement_id and worker.active_run
                for key, worker in self.workers.items()
            ):
                raise NotebookConflict(
                    "Project settings changed while a cell runs in another "
                    "notebook; wait for it or interrupt it, then run this cell"
                )
            await self.automation_runtime.close_session(prior[0])
            self._sessions.pop(engagement_id, None)
        info = await self.automation_runtime.runtime_info(engagement_id=engagement_id)
        if not info.ready:
            await self.automation_runtime.prepare()
        session = await self.automation_runtime.session(
            engagement_id=engagement_id,
            owner_kind="notebook",
            owner_id="project-notebooks",
        )
        managed = self.automation_runtime._sessions[session.id]
        backend = managed.backend
        if not isinstance(backend, ContainerRuntimeSession):
            raise NotebookRuntimeUnavailable(
                "Docker notebook session did not start in Docker"
            )
        self._sessions[engagement_id] = (session.id, policy.revision)
        prefix = [*backend.runner._runtime_argv(), "exec", backend.container_name]
        environment = await self.automation_runtime.notebook_data_directory(
            engagement_id
        )
        if not _environment_complete(environment):
            await self._capture(
                [
                    *prefix,
                    "/usr/bin/python3",
                    "-m",
                    "venv",
                    "--system-site-packages",
                    "/nebula-notebook-env",
                ]
            )
        source = await asyncio.to_thread(self._container_worker_source)
        return [
            *backend.runner._runtime_argv(),
            "exec",
            "--interactive",
            backend.container_name,
            "/nebula-notebook-env/bin/python",
            # -P: a project file must not stand in for a module the worker imports.
            *(
                ("-P", "-c", source)
                if source is not None
                else ("/usr/local/lib/nebula-notebook-worker.py",)
            ),
        ]

    @staticmethod
    def _container_worker_source() -> str | None:
        """This Core's own worker, sent to the container when it starts.

        The prepared image keeps the worker it was built with, and it is only
        built again when its recipe changes. None leaves that copy in charge: a
        Core installed without the worker has no other.
        """

        configured = os.environ.get("NEBULA_NOTEBOOK_RUNTIME_DIR")
        if configured:
            runtime = Path(configured)
            manifest, _ = _runtime_manifest(runtime)
            try:
                data = (runtime / "worker.py").read_bytes()
            except OSError as exc:
                raise NotebookRuntimeUnavailable(
                    "bundled notebook runtime is incomplete; repair the Nebula installation"
                ) from exc
            if _digest(data) != manifest.get("worker_sha256"):
                raise NotebookRuntimeUnavailable(
                    "bundled notebook worker failed verification"
                )
            return data.decode("utf-8")
        worker = _source_worker()
        return worker.read_text(encoding="utf-8") if worker.is_file() else None

    async def _host_environment(
        self, engagement_id: str
    ) -> tuple[Path, Path, Path | None]:
        configured = os.environ.get("NEBULA_NOTEBOOK_RUNTIME_DIR")
        uv: Path | None
        if configured:
            runtime = await self._staged_runtime(Path(configured).resolve(strict=True))
            base_python = runtime / "python" / "bin" / "python3"
            worker = runtime / "worker.py"
            uv = runtime / "uv"
            if not base_python.is_file() or not worker.is_file() or not uv.is_file():
                raise NotebookRuntimeUnavailable(
                    "bundled notebook runtime is incomplete; repair the Nebula installation"
                )
        elif getattr(sys, "frozen", False):
            raise NotebookRuntimeUnavailable(
                "bundled notebook runtime is missing; repair the Nebula installation"
            )
        else:
            base_python = Path(sys.executable)
            worker = _source_worker()
            uv_location = shutil.which("uv")
            uv = Path(uv_location) if uv_location else None
        python = self._host_environment_python(engagement_id)
        environment = python.parent.parent
        if not python.is_file() or not _environment_complete(environment):
            environment.parent.mkdir(parents=True, exist_ok=True)
            await self._capture(
                [
                    str(base_python),
                    "-m",
                    "venv",
                    "--system-site-packages",
                    str(environment),
                ]
            )
        return python, worker, uv

    def _host_environment_python(self, engagement_id: str) -> Path:
        key = hashlib.sha256(engagement_id.encode("utf-8")).hexdigest()[:32]
        return self.data_root / "notebooks" / "envs" / key / "host" / "bin" / "python"

    async def _staged_runtime(self, resource: Path) -> Path:
        manifest, identity = _runtime_manifest(resource)
        destination = self.data_root / "notebooks" / "runtimes" / identity
        if not destination.is_dir():
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = destination.parent / f".{identity}-{uuid4().hex}"
            try:
                await asyncio.to_thread(shutil.copytree, resource, temporary)
                try:
                    os.replace(temporary, destination)
                except OSError:
                    if not destination.is_dir():
                        raise
                    # diagnostic-expected: another Core staged this exact manifest first.
                    shutil.rmtree(temporary)
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)
        for relative, expected in manifest["executables"].items():
            file = (destination / relative).resolve(strict=True)
            if (
                not file.is_relative_to(destination)
                or _digest(file.read_bytes()) != expected
            ):
                raise NotebookRuntimeUnavailable(
                    "bundled notebook runtime failed verification"
                )
        worker = destination / "worker.py"
        if _digest(worker.read_bytes()) != manifest["worker_sha256"]:
            raise NotebookRuntimeUnavailable(
                "bundled notebook worker failed verification"
            )
        return destination

    @staticmethod
    async def _capture(command: builtins.list[str], timeout: float = 120) -> str:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise NotebookRuntimeUnavailable(
                "notebook environment preparation timed out"
            )
        except BaseException:
            # diagnostic-expected: a stopped caller must not leave an install
            # changing the packages behind it.
            if process.returncode is None:
                process.kill()
            await finish_cleanup(process.wait())
            raise
        if process.returncode != 0:
            raise NotebookRuntimeUnavailable(
                (stderr or stdout).decode("utf-8", errors="replace")[:2000]
                or "notebook environment preparation failed"
            )
        return stdout.decode("utf-8", errors="replace")

    async def install_package(
        self, engagement_id: str, path: str, requirement: str
    ) -> dict[str, Any]:
        (await self.read(engagement_id, path))
        match = re.fullmatch(PACKAGE_REQUIREMENT_PATTERN, requirement)
        if match is None:
            raise NotebookError(
                "use a package name, optional extras, and an optional exact version"
            )
        name = match.group("name")
        requested_version = match.group("version")
        if engagement_id in self._package_changes:
            raise NotebookConflict(
                "Project packages are changing; read the installed version before retrying"
            )
        if any(project_id == engagement_id for project_id, _ in self._restarting):
            raise NotebookConflict(
                "A project kernel is restarting; wait before installing packages"
            )
        if await self.active_runs(engagement_id):
            raise NotebookConflict(
                "a project cell is running or queued; wait before installing a package"
            )
        policy = await self.policy(engagement_id)
        if policy.execution_mode == "host" and not policy.host_access_acknowledged:
            raise NotebookPermissionRequired(
                "Acknowledge Host access in Project settings before installing packages"
            )
        self._package_changes.add(engagement_id)
        try:
            if policy.execution_mode != "host":
                # A Docker environment survives Core restarts, but its session does
                # not. Mount it before checking whether an exact pin is present.
                await self._worker_command(engagement_id, policy)
            before = await self.installed_package(engagement_id, path, name)
            if before["installed"] is None:
                raise NotebookRuntimeUnavailable(
                    "installed package version is unknown; read installed_package after the environment is available"
                )
            if (
                requested_version is not None
                and before["installed"]
                and before["version"] == requested_version
            ):
                return {
                    "requirement": requirement,
                    "installed": True,
                    "version": before["version"],
                    "already_present": True,
                    "detail": "Exact version was already present in the selected environment.",
                    "restart_recommended": False,
                }
            if policy.execution_mode == "host":
                python, _, uv = await self._host_environment(engagement_id)
                if uv is None:
                    raise NotebookRuntimeUnavailable(
                        "uv is unavailable in this development environment"
                    )
                command = [
                    str(uv),
                    "pip",
                    "install",
                    "--no-python-downloads",
                    "--python",
                    str(python),
                    requirement,
                ]
                if not policy.network_enabled:
                    command.insert(-1, "--offline")
            else:
                if self.automation_runtime is None:
                    raise NotebookRuntimeUnavailable("project runtime is unavailable")
                session_id, _ = self._sessions[engagement_id]
                backend = self.automation_runtime._sessions[session_id].backend
                assert isinstance(backend, ContainerRuntimeSession)
                command = [
                    *backend.runner._runtime_argv(),
                    "exec",
                    backend.container_name,
                    "/usr/local/bin/uv",
                    "pip",
                    "install",
                    "--no-python-downloads",
                    "--python",
                    "/nebula-notebook-env/bin/python",
                    requirement,
                ]
                if not backend.network_enabled:
                    command.insert(-1, "--offline")
            output = await self._capture(command, timeout=300)
            observed = await self.installed_package(engagement_id, path, name)
            if not observed["installed"]:
                raise NotebookRuntimeUnavailable(
                    "package installation returned success but the selected environment has no matching distribution; read installed_package before retrying"
                )
            if (
                requested_version is not None
                and observed["version"] != requested_version
            ):
                raise NotebookConflict(
                    "installed package version differs from the exact request; read installed_package before retrying"
                )
            return {
                "requirement": requirement,
                "installed": True,
                "version": observed["version"],
                "already_present": False,
                "detail": output[-2000:],
                "restart_recommended": True,
            }
        finally:
            self._package_changes.discard(engagement_id)

    async def installed_package(
        self, engagement_id: str, path: str, name: str
    ) -> dict[str, Any]:
        (await self.read(engagement_id, path))
        if not re.fullmatch(PACKAGE_NAME_PATTERN, name) or len(name) > 200:
            raise NotebookError("choose one exact package name")
        policy = await self.policy(engagement_id)
        if policy.execution_mode == "host":
            if not policy.host_access_acknowledged:
                raise NotebookPermissionRequired(
                    "Acknowledge Host access in Project settings before reading packages"
                )
            python = self._host_environment_python(engagement_id)
            if not python.is_file():
                return {
                    "name": name,
                    "installed": False,
                    "version": None,
                    "environment_ready": False,
                    "execution_mode": policy.execution_mode,
                }
            command = [str(python), "-I", "-c", PACKAGE_METADATA_SCRIPT, name]
        else:
            prior = self._sessions.get(engagement_id)
            if prior is None or prior[1] != policy.revision:
                return {
                    "name": name,
                    "installed": None,
                    "version": None,
                    "environment_ready": False,
                    "execution_mode": policy.execution_mode,
                    "reason": "No current Notebook container is available to inspect the persisted environment.",
                }
            if self.automation_runtime is None:
                raise NotebookRuntimeUnavailable("project runtime is unavailable")
            managed = self.automation_runtime._sessions.get(prior[0])
            if managed is None or not isinstance(
                managed.backend, ContainerRuntimeSession
            ):
                raise NotebookRuntimeUnavailable(
                    "project notebook container is unavailable"
                )
            backend = managed.backend
            command = [
                *backend.runner._runtime_argv(),
                "exec",
                backend.container_name,
                "/nebula-notebook-env/bin/python",
                "-I",
                "-c",
                PACKAGE_METADATA_SCRIPT,
                name,
            ]
        observed = json.loads(await self._capture(command, timeout=30))
        return {
            "name": name,
            "installed": observed["installed"],
            "version": observed["version"],
            "environment_ready": True,
            "execution_mode": policy.execution_mode,
        }

    async def search_package(
        self, engagement_id: str, path: str, name: str
    ) -> dict[str, Any]:
        """Resolve an exact package name through the selected runtime's network boundary."""

        (await self.read(engagement_id, path))
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
            raise NotebookError("enter a Python package name to look up")
        policy = await self.policy(engagement_id)
        if policy.execution_mode == "host" and not policy.host_access_acknowledged:
            raise NotebookPermissionRequired(
                "Acknowledge Host access in Project settings before searching packages"
            )
        if not policy.network_enabled:
            raise NotebookPermissionRequired(
                "Enable project network access to search packages; offline installs remain available"
            )
        script = (
            "import json,sys,urllib.request,urllib.error\n"
            "from urllib.parse import quote\n"
            "url='https://pypi.org/pypi/'+quote(sys.argv[1],safe='')+'/json'\n"
            "try:\n"
            " response=urllib.request.urlopen(url,timeout=10)\n"
            " data=json.load(response)['info']\n"
            " print(json.dumps({'name':data['name'],'version':data['version'],"
            "'summary':data.get('summary','')[:500],'url':data.get('project_url','')}))\n"
            "except urllib.error.HTTPError as error:\n"
            " sys.exit('Package was not found on PyPI' if error.code==404 else 'PyPI returned HTTP '+str(error.code))\n"
        )
        if policy.execution_mode == "host":
            python, _, _ = await self._host_environment(engagement_id)
            command = [str(python), "-c", script, name]
        else:
            if self.automation_runtime is None:
                raise NotebookRuntimeUnavailable("project runtime is unavailable")
            await self._worker_command(engagement_id, policy)
            session_id, _ = self._sessions[engagement_id]
            backend = self.automation_runtime._sessions[session_id].backend
            if (
                not isinstance(backend, ContainerRuntimeSession)
                or not backend.network_enabled
            ):
                raise NotebookPermissionRequired(
                    "Enable Docker project network access to search packages"
                )
            command = [
                *backend.runner._runtime_argv(),
                "exec",
                backend.container_name,
                "/nebula-notebook-env/bin/python",
                "-c",
                script,
                name,
            ]
        try:
            return json.loads(await self._capture(command, timeout=20))
        except (ValueError, NotebookRuntimeUnavailable) as exc:
            raise NotebookRuntimeUnavailable(f"Package lookup failed: {exc}") from exc

    async def shutdown(self) -> None:
        for worker in list(self.workers.values()):
            await worker.close()
        self.workers.clear()
        for task in self._drains.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._drains.values(), return_exceptions=True)
