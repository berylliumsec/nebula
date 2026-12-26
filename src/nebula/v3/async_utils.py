"""Explicit adapters at injectable async/synchronous callback boundaries."""

from __future__ import annotations

from builtins import BaseExceptionGroup
import inspect
import asyncio
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, ParamSpec, TypeVar

_P = ParamSpec("_P")
_T = TypeVar("_T")
MaybeAsync = Callable[_P, _T | Awaitable[_T]]

WorkspaceResolver = Callable[[str], Path | Awaitable[Path]]
# CPU-bound work over more items than this runs in a worker thread.
OFF_LOOP_ITEMS = 2000


async def off_loop(
    size: int, function: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Run synchronous ``function`` off the event loop when ``size`` is large.

    A conversation of hundreds of thousands of messages makes some pure
    functions run for seconds. On the event loop that stalls every request of
    the process and its lease renewal; in a worker thread the loop keeps
    running. Small inputs stay inline, where a thread hop would only add
    latency. ``function`` must not touch the event loop or shared state that
    other tasks change while it runs.
    """
    if size <= OFF_LOOP_ITEMS:
        return function(*args, **kwargs)
    return await asyncio.to_thread(function, *args, **kwargs)


# Longest single sleep of ``sleep_until``.
WALL_CLOCK_SLICE_SECONDS = 15.0


async def sleep_until(when: datetime, now: Callable[[], datetime]) -> None:
    """Wait until the wall clock reads ``when``.

    One long ``asyncio.sleep`` counts monotonic time: it does not run while
    the host is suspended and ignores a corrected clock, so work due at a
    given time would start late. The clock is read again after each slice.
    """

    while (remaining := (when - now()).total_seconds()) > 0:
        await asyncio.sleep(min(remaining, WALL_CLOCK_SLICE_SECONDS))


async def resolve_workspace(resolver: WorkspaceResolver, project_id: str) -> Path:
    result = resolver(project_id)
    return await result if inspect.isawaitable(result) else result


async def call_async(
    callback: MaybeAsync[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Await persistence callbacks, while retaining pure synchronous injections."""
    result = callback(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


_callback_tasks: dict[object, set] = {}


def async_done_callback(callback):
    """Bridge asyncio's synchronous done hook to supervised persistence work."""
    import asyncio
    from .diagnostics import create_diagnostic_task

    def completed(future):
        result = callback(future)
        # Registry-pop callbacks return the task they just removed. That is
        # bookkeeping, not additional persistence work (including cancellation).
        if result is future:
            return
        if inspect.isawaitable(result):
            loop = asyncio.get_running_loop()
            tasks = _callback_tasks.setdefault(loop, set())

            async def join_result():
                return await result

            task = create_diagnostic_task(
                result if asyncio.iscoroutine(result) else join_result(),
                feature="runtime",
                event_code="runtime.persistence_callback",
                failure_message="A completed task's persistence callback failed.",
                name="nebula-persistence-callback",
            )
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    return completed


async def drain_callback_tasks():
    """Finish callbacks before disposing the loop's database engine."""
    import asyncio

    loop = asyncio.get_running_loop()
    tasks = _callback_tasks.get(loop, set())
    failures = []
    while tasks:
        batch = tuple(tasks)
        results = await asyncio.gather(*batch, return_exceptions=True)
        # gather may complete inline for finished tasks, before their scheduled
        # discard callbacks run. Remove only the batch we actually joined.
        tasks.difference_update(batch)
        failures.extend(value for value in results if isinstance(value, BaseException))
    _callback_tasks.pop(loop, None)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise BaseExceptionGroup("Persistence callback cleanup failed", failures)


class ServiceCleanupError(RuntimeError):
    """Every service stop was attempted; these named services reported failure.

    The message names each service and its exception type only, so a worker
    can report it to operators without exception text that may hold private
    values. The first failure remains the cause for diagnostics.
    """

    def __init__(
        self, failures: list[tuple[str, BaseException]], *, contained: bool = False
    ):
        self.services = tuple(name for name, _error in failures)
        # True only when every failed service runs inside this process and
        # owns no child process or external effect outside SQL.
        self.contained = contained
        self.components = tuple(
            f"{name} ({type(error).__name__})" for name, error in failures
        )
        super().__init__(
            f"{len(failures)} Nebula Core service cleanup operation(s) failed: "
            + ", ".join(self.components)
        )


async def cancel_and_join(task: asyncio.Task, *, interval: float = 0.5) -> None:
    """Stop an owned loop task, cancelling again until it has really ended.

    Python 3.11's asyncio.wait_for (used by SQLAlchemy's pool checkout) can
    drop a cancellation without raising (bpo-42130), and a driver error during
    cancel cleanup can replace it with an ordinary exception that the loop
    catches. One cancel() is then consumed and the loop runs on. Each further
    cancel() is delivered at the task's next await. Cancellation is the
    expected outcome; any other failure of the task is raised.
    """
    while not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=interval)
    error = None if task.cancelled() else task.exception()
    if error is not None:
        raise error


async def finish_cleanup(operation: Coroutine[Any, Any, _T]) -> _T:
    """Join owned cleanup even when its caller is cancelled repeatedly."""
    task = asyncio.create_task(
        operation
    )  # diagnostic-expected: this owned task is shielded and joined below; its result or exception is always consumed.
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            # diagnostic-expected: remember caller cancellation until owned cleanup has finished; child cancellation is consumed by result below.
            if not task.cancelled():
                cancellation = exc
        except BaseException:
            # diagnostic-expected: propagate the joined cleanup failure via result below, retaining caller cancellation if both failed.
            break
    try:
        result = task.result()
    except BaseException as exc:
        if cancellation is not None:
            raise BaseExceptionGroup(
                "Cancellation and cleanup failure", [cancellation, exc]
            ) from None
        raise
    if cancellation is not None:
        raise cancellation
    return result


async def settle_tasks(tasks: set, timeout: float) -> bool:
    """Let owned background tasks finish within ``timeout``, then cancel the rest.

    Every task has ended when this returns, so none still holds a database
    connection. False when any had to be cancelled. A failure stays with the
    task's own diagnostics.
    """

    pending = {task for task in tasks if not task.done()}
    if not pending:
        return True
    _, pending = await asyncio.wait(pending, timeout=max(0.0, timeout))
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return not pending


async def close_store_resources(stores) -> None:
    """Drain every store before disposal, preserving failures after cleanup."""

    async def close_all():
        async with AsyncExitStack() as stack:
            databases = {id(store.database): store.database for store in stores}
            for database in databases.values():
                stack.push_async_callback(database.dispose)
            for store in stores:
                stack.push_async_callback(store.event_history.close)
            stack.push_async_callback(drain_callback_tasks)

    await finish_cleanup(close_all())


async def async_first(iterator, default=None):
    if hasattr(iterator, "__aiter__"):
        return await anext(iterator.__aiter__(), default)
    return next(iter(iterator), default)


async def async_any(iterator):
    async for value in iterator:
        if value:
            return True
    return False


async def async_all(iterator):
    async for value in iterator:
        if not value:
            return False
    return True


async def async_collect(iterator):
    return [value async for value in iterator]


async def async_take(iterator, count: int):
    result: list[Any] = []
    try:
        async for value in iterator:
            if len(result) == count:
                break
            result.append(value)
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()
    return result


async def async_map(callback, *iterables):
    return [await call_async(callback, *values) for values in zip(*iterables)]
