"""A notebook whose worker connection ended, and cells that stay silent."""

import asyncio
import importlib.util
import json
import queue
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nebula.v3.domain import AutomationProjectPolicy, Engagement
from nebula.v3.notebooks import NotebookService
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

pytestmark = pytest.mark.anyio

WORKER = """
import json, sys
def send(**frame): print(json.dumps(frame), flush=True)
send(type="ready", python="3")
for line in sys.stdin:
    frame = json.loads(line)
    if frame["op"] == "run":
        run_id = frame["run_id"]
        send(type="event", run_id=run_id, event={"kind": "stream", "content": {"name": "stdout", "text": "x"}})
        send(type="result", run_id=run_id, status="succeeded")
    else:
        send(type="ack", id=frame["id"])
"""


async def test_a_notebook_runs_again_after_its_worker_reader_ended(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = NebulaStore(tmp_path / "store.db")
    project = await store.create(Engagement(name="Notebook"))
    policy = AutomationProjectPolicy(
        engagement_id=project.id, execution_mode="host", host_access_acknowledged=True
    )

    async def project_policy(_engagement_id):
        return policy

    async def command(*_args):
        return [sys.executable, "-c", WORKER]

    notebooks = NotebookService(
        store=store,
        workspace_resolver=lambda _: workspace,
        automation_runtime=SimpleNamespace(project_policy=project_policy),
        data_root=tmp_path / "data",
    )
    notebooks._worker_command = command
    created = await notebooks.create(project.id, "a.ipynb")
    saved = await notebooks.upsert_cell(
        project.id,
        "a.ipynb",
        cell_id=None,
        source="1",
        expected_revision=created["revision"],
        expected_source_hash=None,
    )
    append_event = store.append_event
    failures = [RuntimeError("one synthetic store error")]

    async def failing_once(run_id, kind, payload=None, **options):
        if kind == "notebook.output" and failures:
            raise failures.pop()
        return await append_event(run_id, kind, payload, **options)

    store.append_event = failing_once

    async def run_cell():
        run = await notebooks.start_run(project.id, "a.ipynb", saved["cell_id"])
        result = await notebooks.wait_run(run.id, engagement_id=project.id, timeout=15)
        return result["run"]

    try:
        lost = await run_cell()
        assert lost["status"] == "failed"
        assert "outcome is unknown" in lost["detail"]
        assert (await run_cell())["status"] == "succeeded"

        # A reader that ends between cells is noticed too.
        worker = notebooks.workers[(project.id, "a.ipynb")]
        worker.reader.cancel()
        await asyncio.gather(worker.reader, return_exceptions=True)
        assert (await notebooks.kernel_status(project.id, "a.ipynb"))[
            "state"
        ] == "stopped"
        assert (await run_cell())["status"] == "succeeded"
        assert notebooks.workers[(project.id, "a.ipynb")] is not worker
        assert worker.process.returncode is not None
    finally:
        for left in notebooks.workers.values():
            if left.process.returncode is None:
                left.process.kill()
                await left.process.wait()
        for drain in notebooks._drains.values():
            drain.cancel()
        await asyncio.gather(*notebooks._drains.values(), return_exceptions=True)


def _worker_module(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "jupyter_client",
        SimpleNamespace(AsyncKernelManager=lambda **_: None),
    )
    script = Path(__file__).resolve().parents[2] / "packaging/notebook/worker.py"
    spec = importlib.util.spec_from_file_location("notebook_worker_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("alive", [True, False])
async def test_a_silent_cell_waits_while_its_kernel_lives(monkeypatch, alive):
    module = _worker_module(monkeypatch)
    silent = [queue.Empty()] * 3

    class Client:
        def execute(self, *_args, **_options):
            return "message"

        async def get_iopub_msg(self, timeout):
            if silent:
                raise silent.pop()
            return {
                "parent_header": {"msg_id": "message"},
                "msg_type": "status",
                "content": {"execution_state": "idle"},
            }

        async def get_shell_msg(self):
            return {
                "parent_header": {"msg_id": "message"},
                "content": {"status": "ok"},
            }

    async def is_alive():
        return alive

    frames = []

    async def send(frame):
        frames.append(frame)

    worker = module.Worker()
    worker.kernel = SimpleNamespace(is_alive=is_alive)
    worker.client = Client()
    worker.send = send
    await worker.run("run", "long_silent_call()")

    assert frames[-1]["status"] == ("succeeded" if alive else "failed")
    errors = [frame["event"]["content"] for frame in frames if frame["type"] == "event"]
    if alive:
        assert not errors
    else:
        assert "outcome is unknown" in errors[0]["evalue"]


async def test_a_large_burst_of_printed_text_arrives_whole(monkeypatch):
    module = _worker_module(monkeypatch)
    printed = "\u00e9\x01line\n" * 400_000
    messages = [
        ("stream", {"name": "stdout", "text": printed}),
        ("status", {"execution_state": "idle"}),
    ]

    class Client:
        def execute(self, *_args, **_options):
            return "message"

        async def get_iopub_msg(self, timeout):
            kind, content = messages.pop(0)
            return {
                "parent_header": {"msg_id": "message"},
                "msg_type": kind,
                "content": content,
            }

        async def get_shell_msg(self):
            return {
                "parent_header": {"msg_id": "message"},
                "content": {"status": "ok"},
            }

    frames = []

    async def send(frame):
        frames.append(frame)

    worker = module.Worker()
    worker.kernel = SimpleNamespace()
    worker.client = Client()
    worker.send = send
    await worker.run("run", "print(open('big.log').read())")

    pieces = [frame["event"] for frame in frames if frame["type"] == "event"]
    assert "".join(piece["content"]["text"] for piece in pieces) == printed
    assert {piece["content"]["name"] for piece in pieces} == {"stdout"}
    # Each frame stays under the line length Core reads.
    assert max(len(json.dumps(frame)) for frame in frames) < 2_000_000
    assert frames[-1]["status"] == "succeeded"


async def test_worker_restart_ends_a_busy_kernel_only_when_asked(monkeypatch):
    module = _worker_module(monkeypatch)
    calls = []
    messages: asyncio.Queue = asyncio.Queue()
    updated = {"data": {"text/plain": "2"}, "transient": {"display_id": "d"}}
    messages.put_nowait(
        {
            "parent_header": {"msg_id": "message"},
            "msg_type": "update_display_data",
            "content": updated,
        }
    )

    class Client:
        def execute(self, *_args, **_options):
            return "message"

        async def get_iopub_msg(self, timeout):
            return await messages.get()

        def stop_channels(self):
            calls.append("stop")

        def start_channels(self):
            calls.append("start")

        async def wait_for_ready(self, timeout):
            calls.append("ready")

    async def restart_kernel(now):
        calls.append(f"restart now={now}")

    frames = []

    async def send(frame):
        frames.append(frame)

    worker = module.Worker()
    worker.kernel = SimpleNamespace(restart_kernel=restart_kernel, client=Client)
    worker.client = Client()
    worker.send = send
    await worker.handle({"op": "run", "run_id": "run", "code": "loop()"})
    for _ in range(100):
        await asyncio.sleep(0)
    assert frames[1:] and frames[1]["event"] == {
        "kind": "update_display_data",
        "content": updated,
    }

    await worker.handle({"op": "restart", "id": "1"})
    assert frames[-1] == {"type": "error", "id": "1", "detail": "kernel is busy"}
    assert calls == []

    await worker.handle({"op": "restart", "id": "2", "end_running": True})
    assert frames[-2] == {"type": "result", "run_id": "run", "status": "interrupted"}
    assert frames[-1] == {"type": "ack", "id": "2"}
    assert calls[0] == "restart now=True"
    assert calls[-1] == "ready"
    assert worker.active is None


@pytest.mark.parametrize("own_failure", [True, False])
async def test_worker_keeps_a_cells_own_failure_when_restarted(
    monkeypatch, own_failure
):
    module = _worker_module(monkeypatch)
    messages: asyncio.Queue = asyncio.Queue()
    if own_failure:
        messages.put_nowait(
            {
                "parent_header": {"msg_id": "message"},
                "msg_type": "error",
                "content": {"ename": "ValueError", "evalue": "", "traceback": []},
            }
        )
    killed = asyncio.Event()

    async def get_iopub_msg(timeout):
        if messages.empty():
            await killed.wait()
            raise queue.Empty
        return await messages.get()

    async def restart_kernel(now):
        # The silent cell notices its killed kernel before the restart returns.
        killed.set()
        await asyncio.sleep(0.01)

    async def ready(timeout):
        return None

    async def is_alive():
        return False

    def client():
        return SimpleNamespace(
            execute=lambda *_args, **_options: "message",
            get_iopub_msg=get_iopub_msg,
            stop_channels=lambda: None,
            start_channels=lambda: None,
            wait_for_ready=ready,
        )

    frames = []

    async def send(frame):
        frames.append(frame)

    worker = module.Worker()
    worker.kernel = SimpleNamespace(
        restart_kernel=restart_kernel, client=client, is_alive=is_alive
    )
    worker.client = client()
    worker.send = send
    await worker.handle({"op": "run", "run_id": "run", "code": "cell()"})
    await asyncio.sleep(0.01)
    await worker.handle({"op": "restart", "id": "1", "end_running": True})

    result = next(frame for frame in frames if frame["type"] == "result")
    assert result["status"] == ("failed" if own_failure else "interrupted")
    errors = [frame["event"]["content"] for frame in frames if frame["type"] == "event"]
    assert [error["ename"] for error in errors] == ["ValueError"] * own_failure
