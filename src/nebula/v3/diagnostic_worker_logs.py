"""Bounded reads of the diagnostic logs project and API workers keep.

Each worker process writes its own records under
``runtime/workers/<worker>/logs``, so the host's viewer and export read those
folders too. They outlive their workers and accumulate, so every read is
bounded: folders are ranked by their last recorded failure, and files are read
newest first within a byte budget.

A worker's folder is data, not trusted structure: names are checked, links are
never followed and only regular files are opened. Errors reading one file never
hide the others.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .diagnostic_sensitive import SENSITIVE_DETAIL_FILE_ID

ERROR_LOGS = ("errors.log", "errors.log.1", "errors.log.2")
# One read of recent failures, over every worker.
MAX_ERROR_READ_BYTES = 16 * 1024 * 1024
MAX_ERROR_FILE_BYTES = 2 * 1024 * 1024
# The file list and the support bundle cover the most recently failing workers.
MAX_LISTED_WORKERS = 100
MAX_LISTED_FILES = 300
MAX_EXPORT_BYTES = 64 * 1024 * 1024
_WORKER = re.compile(r"[A-Za-z0-9_-]{1,200}")
_LOG_FILE = re.compile(r"[A-Za-z0-9-]+\.log(?:\.[12])?")


def _iso(seconds: float) -> str:
    # Rounded up, so a record is never later than its file's time.
    return (
        datetime.fromtimestamp(seconds + 0.001, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


@dataclass(frozen=True)
class WorkerLogFile:
    worker: str
    path: Path
    size: int
    modified: float

    @property
    def label(self) -> str:
        return f"workers/{self.worker}/{self.path.name}"


class WorkerLogs:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _folders(self) -> Iterator[tuple[str, Path]]:
        """Each worker's name and log directory, links excluded."""

        try:
            if not stat.S_ISDIR(self.root.lstat().st_mode):
                return
            with os.scandir(self.root) as entries:
                names = [
                    entry.name
                    for entry in entries
                    if _WORKER.fullmatch(entry.name)
                    and entry.is_dir(follow_symlinks=False)
                ]
        except OSError:
            # diagnostic-expected: a Core without project workers has no folder.
            return
        for name in names:
            logs = self.root / name / "logs"
            try:
                if stat.S_ISDIR(logs.lstat().st_mode):
                    yield name, logs
            except OSError:
                # diagnostic-expected: this worker never opened its logs.
                continue

    @staticmethod
    def _file(worker: str, path: Path) -> WorkerLogFile | None:
        try:
            details = path.lstat()
        except OSError:
            # diagnostic-expected: a rotation need not exist, or was just replaced.
            return None
        if not stat.S_ISREG(details.st_mode) or details.st_size == 0:
            return None
        return WorkerLogFile(worker, path, details.st_size, details.st_mtime)

    def files(self) -> tuple[list[WorkerLogFile], int]:
        """Non-empty log files of the latest workers, and how many workers were left out."""

        ranked: list[tuple[float, str, Path]] = []
        for worker, logs in self._folders():
            try:
                ranked.append(((logs / "errors.log").lstat().st_mtime, worker, logs))
            except OSError:
                # diagnostic-expected: a worker with no failure log ranks last.
                ranked.append((0.0, worker, logs))
        ranked.sort(reverse=True)
        found: list[WorkerLogFile] = []
        included = 0
        for _modified, worker, logs in ranked[:MAX_LISTED_WORKERS]:
            try:
                names = sorted(
                    name for name in os.listdir(logs) if _LOG_FILE.fullmatch(name)
                )
            except OSError:
                # diagnostic-expected: the folder went away while it was listed.
                names = []
            files = [
                item
                for name in names
                if (item := self._file(worker, logs / name)) is not None
            ]
            if len(found) + len(files) > MAX_LISTED_FILES:
                break
            found.extend(files)
            included += 1
        return found, len(ranked) - included

    @staticmethod
    def read(
        file: WorkerLogFile, *, maximum: int
    ) -> tuple[list[dict[str, Any]], int, int]:
        """The newest records of one file, its unreadable lines and bytes read."""

        descriptor = os.open(
            file.path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
        with os.fdopen(descriptor, "rb") as handle:
            details = os.fstat(handle.fileno())
            if not stat.S_ISREG(details.st_mode):
                raise OSError("a worker log is not a regular file")
            start = max(0, details.st_size - maximum)
            handle.seek(start)
            data = handle.read(maximum)
        lines = data.split(b"\n")
        if start:
            # The first line is cut by the bound, not torn.
            lines = lines[1:]
        # A live worker may be writing the last line, which has no newline yet.
        unfinished = lines.pop() if lines else b""
        records: list[dict[str, Any]] = []
        skipped = 0
        for line in lines:
            if not line.strip():
                continue
            payload = _record(line)
            if payload is None:
                skipped += 1
            else:
                records.append(payload)
        if (last := _record(unfinished)) is not None:
            records.append(last)
        return records, skipped, len(data)

    def errors(
        self,
        *,
        limit: int,
        after: str | None,
        matches: Callable[[dict[str, Any]], bool],
        failed: Callable[[WorkerLogFile, OSError], None],
        unreadable: Callable[[WorkerLogFile, int], None],
    ) -> list[tuple[WorkerLogFile, dict[str, Any]]]:
        """The newest matching failures over every worker, newest files first."""

        files = [
            item
            for worker, logs in self._folders()
            for name in ERROR_LOGS
            if (item := self._file(worker, logs / name)) is not None
        ]
        files.sort(key=lambda item: item.modified, reverse=True)
        found: list[tuple[WorkerLogFile, dict[str, Any]]] = []
        budget = MAX_ERROR_READ_BYTES
        for file in files:
            newest = _iso(file.modified)
            if budget <= 0 or (after and newest <= after):
                break
            # Once enough failures are later than anything in this file, no
            # remaining file can change the answer.
            if len(found) >= limit and newest < _timestamp(found[limit - 1][1]):
                break
            try:
                records, skipped, used = self.read(
                    file, maximum=min(MAX_ERROR_FILE_BYTES, budget)
                )
            except FileNotFoundError:
                # diagnostic-expected: rotated away since it was listed.
                continue
            except OSError as error:
                # diagnostic-expected: reported by the caller; other workers still read.
                failed(file, error)
                continue
            budget -= used
            unreadable(file, skipped)
            found.extend((file, item) for item in records if matches(item))
            found.sort(key=lambda item: _timestamp(item[1]), reverse=True)
            del found[limit:]
        return found

    def detail_roots(self, error_id: str) -> list[Path]:
        """Worker detail stores holding protected detail for this failure."""

        if not SENSITIVE_DETAIL_FILE_ID.fullmatch(error_id):
            return []
        return [
            logs.parent / "diagnostic-details"
            for worker, logs in self._folders()
            if self._detail(worker, error_id)
        ]

    def has_detail(self, worker: str, error_id: object) -> bool:
        return (
            isinstance(error_id, str)
            and SENSITIVE_DETAIL_FILE_ID.fullmatch(error_id) is not None
            and self._detail(worker, error_id)
        )

    def _detail(self, worker: str, error_id: str) -> bool:
        details = self.root / worker / "diagnostic-details"
        try:
            return (
                stat.S_ISDIR(details.lstat().st_mode)
                and stat.S_ISDIR((details / "core").lstat().st_mode)
                and stat.S_ISREG(
                    (details / "core" / f"{error_id}.json").lstat().st_mode
                )
            )
        except OSError:
            # diagnostic-expected: this worker kept no protected detail on disk.
            return False


def _timestamp(record: dict[str, Any]) -> str:
    return str(record.get("timestamp", ""))


def _record(line: bytes) -> dict[str, Any] | None:
    try:
        payload = json.loads(line)
    except (ValueError, RecursionError):
        # diagnostic-expected: the caller counts a torn line.
        return None
    return payload if isinstance(payload, dict) else None
