"""Nebula's own token totals per runtime profile, kept current in the background.

Usage and credits shows how many tokens Nebula recorded for each provider and
harness profile. Reading whole records to add them up decoded every chat turn
ever stored, with its request snapshot, on each page load, which on a large
Core took longer than the page's time limit. These totals read only the usage
fields, once in full and then only the records updated since the last pass.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .diagnostics import create_diagnostic_task
from .domain import (
    AgentAttempt,
    AgentRun,
    ChatTurn,
    ContextOwnerType,
    ContextSnapshot,
    Entity,
    HarnessSession,
    HarnessTurn,
)
from .storage import NebulaStore

# Records committed out of order still reach the next pass.
UPDATE_OVERLAP = timedelta(minutes=2)
# A full pass drops records deleted since the last one.
FULL_REBUILD_SECONDS = 6 * 60 * 60
# How long a page read waits for the totals before showing them as pending.
READ_WAIT_SECONDS = 5.0

PROVIDER_SCOPE = "Nebula chat turns, native mission attempts and context compactions"
HARNESS_SCOPE = "Nebula harness turns"

_FIELDS: dict[type[Entity], dict[str, str]] = {
    ChatTurn: {
        "backend": "backend",
        "profile": "provider_profile_id",
        "usage": "usage",
    },
    AgentRun: {"backend": "backend", "profile": "supervisor_provider_id"},
    AgentAttempt: {
        "tokens": "tokens_used",
        "profile": "provider_profile_id",
        "run": "run_id",
    },
    ContextSnapshot: {
        "usage": "usage",
        "owner_type": "owner_type",
        "owner": "owner_id",
        "profile": "provider_profile_id",
    },
    HarnessSession: {"profile": "harness_profile_id"},
    HarnessTurn: {"usage": "usage", "session": "harness_session_id"},
}


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _usage(value: Any) -> tuple[int, int, int, int]:
    """input, output, total and cached input tokens of a stored usage object."""

    if not isinstance(value, dict):
        return (0, 0, 0, 0)
    return (
        _count(value.get("input_tokens")),
        _count(value.get("output_tokens")),
        _count(value.get("total_tokens")),
        _count(value.get("cached_input_tokens")),
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


@dataclass
class _Snapshot:
    records: dict[type[Entity], dict[str, dict[str, Any]]] = field(
        default_factory=lambda: {model: {} for model in _FIELDS}
    )
    cursors: dict[type[Entity], datetime | None] = field(
        default_factory=lambda: {model: None for model in _FIELDS}
    )
    built_at: float = 0.0


class RecordedUsageTotals:
    """Token totals per profile from a narrow, incremental read of usage fields."""

    def __init__(self, store: NebulaStore) -> None:
        self.store = store
        self._current: _Snapshot | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def ready(self) -> bool:
        return self._current is not None

    async def _pass(self, snapshot: _Snapshot) -> None:
        for model, fields in _FIELDS.items():
            cursor = snapshot.cursors[model]
            since = None if cursor is None else cursor - UPDATE_OVERLAP
            newest = cursor
            records = snapshot.records[model]
            async for entity_id, updated_at, values in self.store.iter_entity_fields(
                model, fields, updated_since=since
            ):
                records[entity_id] = values
                if newest is None or updated_at > newest:
                    newest = updated_at
            snapshot.cursors[model] = newest

    async def _refresh(self) -> None:
        current = self._current
        if (
            current is None
            or time.monotonic() - current.built_at > FULL_REBUILD_SECONDS
        ):
            fresh = _Snapshot()
            await self._pass(fresh)
            fresh.built_at = time.monotonic()
            self._current = fresh
            return
        await self._pass(current)

    def _start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = create_diagnostic_task(
                self._refresh(),
                feature="providers",
                event_code="providers.runtime_usage_totals_failed",
                failure_message="Nebula's recorded token totals could not be updated.",
                name="nebula-runtime-usage-totals",
            )
        return self._task

    async def read(
        self,
        providers: set[str],
        harnesses: set[str],
        *,
        wait_seconds: float = READ_WAIT_SECONDS,
    ) -> dict[tuple[str, str], dict[str, int]] | None:
        """Totals per ``(kind, profile_id)``, or None until the first pass ends.

        Each read starts an update and waits briefly for it; a slow update
        keeps running in the background and the last totals are returned.
        """

        task = self._start()
        with suppress(TimeoutError, asyncio.CancelledError, Exception):
            # diagnostic-expected: the task records its own failure; a read
            # returns the last totals rather than failing the page.
            await asyncio.wait_for(asyncio.shield(task), timeout=wait_seconds)
        current = self._current
        return None if current is None else _totals(current, providers, harnesses)

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                # diagnostic-expected: shutdown cancels an in-flight update.
                await task


def _totals(
    snapshot: _Snapshot, providers: set[str], harnesses: set[str]
) -> dict[tuple[str, str], dict[str, int]]:
    """The same totals the full-record scan produced, from the usage fields."""

    rows: dict[tuple[str, str], dict[str, int]] = {}

    def add(
        kind: str,
        profile_id: str | None,
        usage: tuple[int, int, int, int],
        *,
        total_only: int = 0,
    ) -> None:
        if profile_id is None or profile_id not in (
            providers if kind == "provider" else harnesses
        ):
            return
        row = rows.setdefault(
            (kind, profile_id),
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cached_input_tokens": 0,
                "turns": 0,
            },
        )
        row["input_tokens"] += usage[0]
        row["output_tokens"] += usage[1]
        row["total_tokens"] += usage[2] + total_only
        row["cached_input_tokens"] += usage[3]
        row["turns"] += 1

    records = snapshot.records
    for values in records[ChatTurn].values():
        usage = _usage(values.get("usage"))
        if (values.get("backend") or "provider") == "provider" and usage[2]:
            add("provider", _text(values.get("profile")), usage)
    native_runs = {
        run_id: _text(values.get("profile"))
        for run_id, values in records[AgentRun].items()
        if (values.get("backend") or "native") == "native"
        and _text(values.get("profile")) in providers
    }
    counted_runs: set[str] = set()
    for values in records[AgentAttempt].values():
        tokens = _count(values.get("tokens"))
        if not tokens:
            continue
        run_id = _text(values.get("run"))
        profile_id = _text(values.get("profile")) or native_runs.get(run_id or "")
        if profile_id in providers:
            add("provider", profile_id, (0, 0, 0, 0), total_only=tokens)
            if run_id:
                counted_runs.add(run_id)
    for values in records[ContextSnapshot].values():
        usage = _usage(values.get("usage"))
        if not usage[2]:
            continue
        # Native attempt totals already include their run's compaction use.
        if (
            values.get("owner_type") == ContextOwnerType.AGENT_RUN.value
            and values.get("owner") in counted_runs
        ):
            continue
        add("provider", _text(values.get("profile")), usage)
    sessions = {
        session_id: _text(values.get("profile"))
        for session_id, values in records[HarnessSession].items()
    }
    for values in records[HarnessTurn].values():
        usage = _usage(values.get("usage"))
        if usage[2]:
            add("harness", sessions.get(_text(values.get("session")) or ""), usage)
    return rows
