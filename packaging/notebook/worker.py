"""Private, persistent Jupyter worker. Only framed JSON is written to stdout."""

from __future__ import annotations

import asyncio
import json
import queue
import sys
import traceback
from typing import Any

from jupyter_client import AsyncKernelManager

# How often a silent cell's kernel is checked for having died.
KERNEL_CHECK_SECONDS = 5
# The kernel joins what a cell prints within moments into one message. Sent in
# pieces this long, printed text always fits a frame, however it is encoded.
STREAM_PIECE_CHARACTERS = 300_000


class Worker:
    def __init__(self) -> None:
        self.kernel = AsyncKernelManager(kernel_name="python3")
        self.client: Any = None
        self.active: asyncio.Task[None] | None = None
        self.output_lock = asyncio.Lock()
        self.restarting = False

    async def send(self, frame: dict[str, Any]) -> None:
        async with self.output_lock:
            sys.stdout.write(
                json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            sys.stdout.flush()

    async def start(self) -> None:
        await self.kernel.start_kernel()
        self.client = self.kernel.client()
        self.client.start_channels()
        await self.client.wait_for_ready(timeout=30)
        await self.send({"type": "ready", "python": sys.version.split()[0]})

    async def run(self, run_id: str, code: str) -> None:
        assert self.client is not None
        status = "succeeded"
        idle = False
        try:
            message_id = self.client.execute(
                code, allow_stdin=False, store_history=True
            )
            await self.send({"type": "ack", "run_id": run_id})
            while not idle:
                try:
                    message = await self.client.get_iopub_msg(
                        timeout=KERNEL_CHECK_SECONDS
                    )
                except queue.Empty:
                    # A cell may print nothing for hours; only a dead kernel
                    # ends the wait.
                    if await self.kernel.is_alive():
                        continue
                    raise RuntimeError(
                        "The kernel stopped while this cell ran. The cell's "
                        "outcome is unknown. Restart the kernel before the next cell."
                    ) from None
                if message.get("parent_header", {}).get("msg_id") != message_id:
                    continue
                kind = message.get("msg_type")
                content = message.get("content", {})
                if kind == "status" and content.get("execution_state") == "idle":
                    idle = True
                elif kind in {
                    "stream",
                    "execute_result",
                    "display_data",
                    "update_display_data",
                    "error",
                    "clear_output",
                }:
                    text = content.get("text") if kind == "stream" else None
                    if isinstance(text, str) and len(text) > STREAM_PIECE_CHARACTERS:
                        for start in range(0, len(text), STREAM_PIECE_CHARACTERS):
                            piece = text[start : start + STREAM_PIECE_CHARACTERS]
                            await self.send(
                                {
                                    "type": "event",
                                    "run_id": run_id,
                                    "event": {
                                        "kind": kind,
                                        "content": {**content, "text": piece},
                                    },
                                }
                            )
                        continue
                    event = {"kind": kind, "content": content}
                    encoded = json.dumps(event, ensure_ascii=False).encode("utf-8")
                    if len(encoded) > 2_000_000:
                        note = "[Notebook output exceeded 2 MB and is not shown]"
                        transient = content.get("transient") or {}
                        if transient.get("display_id"):
                            # Keep the ID, so a later update still finds it.
                            event["content"] = {
                                "data": {"text/plain": note},
                                "metadata": {},
                                "transient": {"display_id": transient["display_id"]},
                            }
                        else:
                            event = {
                                "kind": "stream",
                                "content": {"name": "stderr", "text": note},
                            }
                    await self.send({"type": "event", "run_id": run_id, "event": event})
                    if kind == "error":
                        status = "failed"
            reply = await asyncio.wait_for(self.client.get_shell_msg(), timeout=30)
            if reply.get("parent_header", {}).get("msg_id") == message_id:
                if reply.get("content", {}).get("status") != "ok":
                    status = "failed"
        except asyncio.CancelledError:
            # A cell that had already finished or failed keeps that result.
            if not idle and status != "failed":
                status = "interrupted"
            raise
        except Exception as exc:
            if self.restarting:
                # The restart killed the kernel, not the cell.
                if not idle and status != "failed":
                    status = "interrupted"
            else:
                status = "failed"
                await self.send(
                    {
                        "type": "event",
                        "run_id": run_id,
                        "event": {
                            "kind": "error",
                            "content": {
                                "ename": type(exc).__name__,
                                "evalue": str(exc),
                                "traceback": traceback.format_exception(exc),
                            },
                        },
                    }
                )
        finally:
            await self.send({"type": "result", "run_id": run_id, "status": status})
            self.active = None

    async def handle(self, frame: dict[str, Any]) -> None:
        operation = frame.get("op")
        request_id = frame.get("id")
        if operation == "run":
            if self.active is not None:
                await self.send(
                    {"type": "error", "id": request_id, "detail": "kernel is busy"}
                )
                return
            run_id = str(frame["run_id"])
            self.active = asyncio.create_task(self.run(run_id, str(frame["code"])))
        elif operation == "interrupt":
            await self.kernel.interrupt_kernel()
            await self.send({"type": "ack", "id": request_id})
        elif operation == "restart":
            if self.active is not None and frame.get("end_running") is not True:
                await self.send(
                    {"type": "error", "id": request_id, "detail": "kernel is busy"}
                )
                return
            self.restarting = True
            try:
                # Kills the kernel, so a cell that ignores interrupts ends too.
                await self.kernel.restart_kernel(now=True)
            finally:
                if (active := self.active) is not None:
                    active.cancel()
                    await asyncio.gather(active, return_exceptions=True)
                self.restarting = False
            self.client.stop_channels()
            self.client = self.kernel.client()
            self.client.start_channels()
            await self.client.wait_for_ready(timeout=30)
            await self.send({"type": "ack", "id": request_id})
        elif operation == "shutdown":
            await self.send({"type": "ack", "id": request_id})
            raise SystemExit(0)
        else:
            await self.send(
                {"type": "error", "id": request_id, "detail": "unknown operation"}
            )


async def main() -> None:
    worker = Worker()
    try:
        await worker.start()
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            request_id = None
            try:
                frame = json.loads(line)
                request_id = frame.get("id")
                await worker.handle(frame)
            except SystemExit:
                break
            except Exception as exc:
                await worker.send(
                    {"type": "error", "id": request_id, "detail": str(exc)}
                )
    finally:
        if worker.active is not None:
            worker.active.cancel()
            await asyncio.gather(worker.active, return_exceptions=True)
        if worker.client is not None:
            worker.client.stop_channels()
        await worker.kernel.shutdown_kernel(now=True)


if __name__ == "__main__":
    asyncio.run(main())
