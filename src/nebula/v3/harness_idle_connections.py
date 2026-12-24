"""Close the vendor processes that finished child chats left running.

A harness session keeps its vendor connection between turns: the CLI process
and the MCP gateway helper it starts. Every Butler check and subagent gets a
session of its own and rarely another turn, so without this sweep each one
kept both processes until its worker was replaced.

Closing is the detach a project handoff already uses. The session row stays
idle with its saved vendor thread, and a later turn resumes that thread in a
new process. This limits nothing: no turn is refused.

Only child chats are swept. The operator's own conversations keep their warm
process, which file rewind and Grok's discovered commands need.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from .diagnostics import create_diagnostic_task, record_caught_exception
from .domain import ChatSession, HarnessSession, utc_now
from .project_hold_gate import is_child_chat

# Long enough for a parent's follow-up to reach a warm process.
IDLE_CONNECTION_SECONDS = 15 * 60.0
IDLE_CONNECTION_SWEEP_SECONDS = 60.0
# A stop lets a close already under way finish, so its process is not orphaned.
IDLE_CONNECTION_STOP_SECONDS = 10.0


async def idle_child_releasable(
    runtime: Any, session: HarnessSession, idle_for: timedelta
) -> bool:
    """Whether ``session`` is a child chat's, idle long enough, and resumable."""

    if (
        not session.external_session_id
        or utc_now() - session.last_activity_at < idle_for
    ):
        return False
    # Outside host mode Codex and Claude can work inside the gateway's own
    # directory, which closing the gateway deletes with whatever they wrote.
    gateway = runtime._gateways.get(session.id)
    if gateway is not None and (gateway.root / "vendor-workspace").exists():
        return False
    chats = await runtime.store.find_entities(
        ChatSession, {"harness_session_id": session.id}, limit=2
    )
    return bool(chats) and all(
        (is_child_chat(chat) or bool(chat.metadata.get("butler_recovery_case_id")))
        and chat.id not in runtime._dispatching_goal_sessions
        for chat in chats
    )


class IdleConnectionRelease:
    """Run the sweep on its own task, so slow closes delay no other recovery."""

    def __init__(
        self,
        harness_runtime: Any,
        *,
        started: asyncio.Event,
        period: float = IDLE_CONNECTION_SWEEP_SECONDS,
        idle_for: timedelta = timedelta(seconds=IDLE_CONNECTION_SECONDS),
    ) -> None:
        self._runtime = harness_runtime
        self._started = started
        self._period = period
        self._idle_for = idle_for
        self._sweeping = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    async def startup(self) -> None:
        self._task = create_diagnostic_task(
            self._run(),
            feature="harnesses",
            event_code="harnesses.idle_connection_loop",
            failure_message="Idle harness connection release stopped unexpectedly.",
            name="nebula-idle-harness-connections",
        )

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        try:
            async with asyncio.timeout(IDLE_CONNECTION_STOP_SECONDS):
                async with self._sweeping:
                    task.cancel()
        except TimeoutError:  # diagnostic-expected: a vendor that will not close must not hold Core's stop
            task.cancel()
        await asyncio.wait({task})

    async def _run(self) -> None:
        await self._started.wait()
        while True:
            await asyncio.sleep(self._period)
            async with self._sweeping:
                try:
                    await self._runtime.release_idle_connections(
                        idle_for=self._idle_for
                    )
                except Exception as exc:
                    record_caught_exception(
                        "harnesses",
                        "harnesses.idle_connection_sweep_failed",
                        "Idle harness connections could not be released; the next pass retries.",
                        exc,
                        stage="idle-release",
                        operation_failed=True,
                    )
