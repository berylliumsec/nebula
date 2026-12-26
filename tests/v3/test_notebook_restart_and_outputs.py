"""Restarting a busy notebook kernel, and what is kept of a cell's output."""

import asyncio
import json
import random
import sys
from types import SimpleNamespace

import pytest

from nebula.v3 import notebooks as notebooks_module
from nebula.v3.domain import AutomationProjectPolicy, Engagement
from nebula.v3.notebooks import NotebookConflict, NotebookService
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

pytestmark = pytest.mark.anyio

# A cell's source is a list of output events, where "repeat" lengthens the text
# and the list itself repeats "times", or a word: "hang"
# ignores interrupts, "mute" also stops the worker from answering anything,
# "fails" fails by itself just as a restart arrives, "stuck" never exits. A list
# with "hang" keeps running after its output.
WORKER = """
import json, pathlib, sys, time
def send(**frame): print(json.dumps(frame), flush=True)
send(type="ready", python="3")
running = None
for line in sys.stdin:
    frame = json.loads(line)
    if frame["op"] == "run":
        running = frame["run_id"]
        code = frame["code"]
        if code in ("hang", "mute", "fails", "stuck"):
            send(type="event", run_id=running, event={"kind": "stream", "content": {"name": "stdout", "text": "started"}})
            while code == "mute":
                time.sleep(60)
            continue
        source = json.loads(frame["code"])
        for event in source["events"] * source["times"]:
            data = event["content"].get("data")
            if data:
                data = {"text/plain": data["text/plain"] * event.get("repeat", 1)}
                event = {**event, "content": {**event["content"], "data": data}}
            send(type="event", run_id=running, event=event)
        if source["hang"]:
            continue
        send(type="result", run_id=running, status="succeeded")
        running = None
    elif frame["op"] == "restart" and running:
        if not frame.get("end_running"):
            send(type="error", id=frame["id"], detail="kernel is busy")
            continue
        send(type="result", run_id=running, status="failed" if code == "fails" else "interrupted")
        running = None
        send(type="ack", id=frame["id"])
    elif frame["op"] == "shutdown":
        send(type="ack", id=frame["id"])
        if running:
            send(type="result", run_id=running, status="interrupted")
            time.sleep(60 if code == "stuck" else 0.5)
        pathlib.Path("kernel-gone").touch()
        sys.exit()
    else:
        send(type="ack", id=frame["id"])
"""


def text(value, name="stdout"):
    return {"kind": "stream", "content": {"name": name, "text": value}}


def display(value, display_id=None, kind="display_data", repeat=1):
    transient = {"display_id": display_id} if display_id else {}
    return {
        "kind": kind,
        "repeat": repeat,
        "content": {
            "data": {"text/plain": value},
            "metadata": {},
            "transient": transient,
        },
    }


def clear(wait=False):
    return {"kind": "clear_output", "content": {"wait": wait}}


@pytest.fixture
async def notebook(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = NebulaStore(tmp_path / "store.db")
    project = await store.create(Engagement(name="Notebook"))
    policy = AutomationProjectPolicy(
        engagement_id=project.id, execution_mode="host", host_access_acknowledged=True
    )

    async def project_policy(_engagement_id):
        return policy

    def change_policy():
        nonlocal policy
        policy = policy.model_copy(update={"revision": policy.revision + 1})

    async def command(*_args):
        return [sys.executable, "-c", WORKER]

    service = NotebookService(
        store=store,
        workspace_resolver=lambda _: workspace,
        automation_runtime=SimpleNamespace(project_policy=project_policy),
        data_root=tmp_path / "data",
    )
    service._worker_command = command
    await service.create(project.id, "a.ipynb")

    async def add(source):
        current = await service.read(project.id, "a.ipynb")
        saved = await service.upsert_cell(
            project.id,
            "a.ipynb",
            cell_id=None,
            source=source,
            expected_revision=current["revision"],
            expected_source_hash=None,
        )
        return saved["cell_id"]

    async def ledger(run):
        state = await service.run(run.id, engagement_id=project.id)
        return [
            event["payload"]
            for event in state["events"]
            if event["event_type"] == "notebook.output"
        ]

    async def start(source, times=1, hang=False):
        if not isinstance(source, str):
            source = json.dumps({"events": source, "times": times, "hang": hang})
        cell_id = await add(source)
        return await service.start_run(project.id, "a.ipynb", cell_id)

    async def finish(run):
        waited = await service.wait_run(run.id, engagement_id=project.id, timeout=15)
        cells = (await service.read(project.id, "a.ipynb"))["document"]["cells"]
        cell = next(item for item in cells if item["id"] == run.cell_id)
        return waited["run"], cell["outputs"]

    async def started(run):
        for _ in range(500):
            if service._output_events.get(run.id):
                state = await service.run(run.id, engagement_id=project.id)
                if any(e["event_type"] == "notebook.output" for e in state["events"]):
                    return
            await asyncio.sleep(0.01)
        raise AssertionError("the cell did not start")

    try:
        yield SimpleNamespace(
            service=service,
            project=project,
            start=start,
            finish=finish,
            started=started,
            ledger=ledger,
            change_policy=change_policy,
            path=workspace / "a.ipynb",
        )
    finally:
        for left in service.workers.values():
            if left.process.returncode is None:
                left.process.kill()
                await left.process.wait()
        for drain in service._drains.values():
            drain.cancel()
        await asyncio.gather(*service._drains.values(), return_exceptions=True)


async def test_confirmed_restart_ends_a_cell_that_ignores_interrupts(notebook):
    service, project = notebook.service, notebook.project
    running = await notebook.start("hang")
    await notebook.started(running)
    queued = await notebook.start([text("never")])
    await service.interrupt(running.id, engagement_id=project.id)

    with pytest.raises(NotebookConflict, match="running or queued"):
        await service.restart(project.id, "a.ipynb")
    result = await service.restart(project.id, "a.ipynb", end_running_cells=True)

    assert result["restarted"] is True
    assert result["state"] == "idle"
    ended, outputs = await notebook.finish(running)
    assert ended["status"] == "interrupted"
    assert "may already have had effects" in ended["detail"]
    assert [output["text"] for output in outputs] == ["started"]
    skipped, outputs = await notebook.finish(queued)
    assert skipped["status"] == "interrupted"
    assert "before this cell ran" in skipped["detail"]
    assert outputs == []
    again, outputs = await notebook.finish(await notebook.start([text("fresh")]))
    assert again["status"] == "succeeded"
    assert outputs[0]["text"] == "fresh"


async def test_confirmed_restart_ends_a_worker_that_does_not_answer(
    notebook, monkeypatch
):
    monkeypatch.setattr(notebooks_module, "WORKER_REPLY_SECONDS", 0.2, raising=False)
    monkeypatch.setattr(notebooks_module, "WORKER_EXIT_SECONDS", 0.2, raising=False)
    service, project = notebook.service, notebook.project
    running = await notebook.start("mute")
    await notebook.started(running)
    worker = service.workers[(project.id, "a.ipynb")]

    result = await service.restart(project.id, "a.ipynb", end_running_cells=True)

    assert result["restarted"] is True
    assert result["state"] == "absent"
    assert worker.process.returncode is not None
    ended, _outputs = await notebook.finish(running)
    assert ended["status"] == "interrupted"
    assert "did not confirm" in ended["detail"]
    assert "may already have had effects" in ended["detail"]
    again, _outputs = await notebook.finish(await notebook.start([text("fresh")]))
    assert again["status"] == "succeeded"


async def test_outputs_over_the_notebook_limit_keep_the_cells_own_status(
    notebook, monkeypatch
):
    monkeypatch.setattr(notebooks_module, "MAX_NOTEBOOK_BYTES", 6_000)
    events = [display(letter, repeat=1_500) for letter in "abcdef"]
    run, outputs = await notebook.finish(await notebook.start([*events, text("end")]))

    assert run["status"] == "succeeded"
    assert notebook.path.stat().st_size <= 6_000
    kept = [output["data"]["text/plain"][0] for output in outputs if "data" in output]
    assert kept == ["a", "b"][: len(kept)] and kept
    assert "end" in [output.get("text") for output in outputs]
    note = outputs[-1]
    assert note["name"] == "stderr"
    assert f"{6 - len(kept)} outputs" in note["text"]
    assert "20 MB" in note["text"]


async def test_a_failed_output_save_does_not_change_a_cells_status(
    notebook, monkeypatch
):
    async def refuse(*_args):
        raise OSError("no space left on device")

    monkeypatch.setattr(notebook.service.documents, "save_outputs", refuse)
    run, _outputs = await notebook.finish(await notebook.start([text("done")]))
    assert run["status"] == "succeeded"
    assert "output could not be saved" in run["detail"]
    assert "no space left" in run["detail"]


async def test_display_updates_and_clears_are_applied_to_saved_output(notebook):
    run, outputs = await notebook.finish(
        await notebook.start(
            [
                text("gone"),
                clear(),
                display("first", "a"),
                display("other", "b"),
                display("second", "a", kind="update_display_data"),
                display("lost", "unknown", kind="update_display_data"),
            ]
        )
    )
    assert run["status"] == "succeeded"
    assert [output["data"]["text/plain"] for output in outputs] == ["second", "other"]
    assert {output["output_type"] for output in outputs} == {"display_data"}
    assert all("transient" not in output for output in outputs)

    # A waiting clear acts only when the next output arrives.
    _run, outputs = await notebook.finish(
        await notebook.start([text("1"), clear(True), text("2"), clear(True)])
    )
    assert [output["text"] for output in outputs] == ["2"]


async def test_a_redrawing_cell_keeps_only_its_newest_output_in_memory(
    notebook, monkeypatch
):
    monkeypatch.setattr(notebooks_module, "MAX_NOTEBOOK_BYTES", 20_000)
    kept = []
    on_event = notebook.service._on_event

    async def observe(run_id, event):
        await on_event(run_id, event)
        held = notebook.service._output_events[run_id]
        kept.append(len(json.dumps(getattr(held, "outputs", held), default=str)))

    monkeypatch.setattr(notebook.service, "_on_event", observe)
    frames = [[clear(True), display(str(n), repeat=1_000)] for n in range(10)]
    _run, outputs = await notebook.finish(
        await notebook.start([event for frame in frames for event in frame], 5)
    )
    assert max(kept) < 3_000
    assert [output["data"]["text/plain"][0] for output in outputs] == ["9"]

    kept.clear()
    await notebook.finish(await notebook.start([display("x", repeat=1_000)], 60))
    assert max(kept) <= 30_000


@pytest.mark.parametrize("exits", [True, False])
async def test_policy_change_restart_says_ended_only_once_the_kernel_is_gone(
    notebook, monkeypatch, exits
):
    monkeypatch.setattr(
        notebooks_module, "WORKER_EXIT_SECONDS", 5 if exits else 0.2, raising=False
    )
    service, project = notebook.service, notebook.project
    running = await notebook.start("hang" if exits else "stuck")
    await notebook.started(running)
    notebook.change_policy()

    result = await service.restart(project.id, "a.ipynb", end_running_cells=True)

    assert result["state"] == "absent"
    assert (notebook.path.parent / "kernel-gone").exists() is exits
    ended, _outputs = await notebook.finish(running)
    assert ended["status"] == "interrupted"
    assert ("did not confirm" in ended["detail"]) is not exits
    assert "may already have had effects" in ended["detail"]


async def test_a_cell_that_failed_by_itself_is_not_recorded_as_ended(notebook):
    service, project = notebook.service, notebook.project
    running = await notebook.start("fails")
    await notebook.started(running)
    await service.restart(project.id, "a.ipynb", end_running_cells=True)
    failed, _outputs = await notebook.finish(running)
    assert (failed["status"], failed["detail"]) == ("failed", "")


def shown(value, events):
    """The text a reader of these ledger events sees."""

    folded = notebooks_module.CellOutputs()
    for event in events:
        folded.apply(event)
    return [
        output.get("text") or output["data"]["text/plain"] for output in folded.outputs
    ] == value


async def test_redrawn_frames_are_not_all_stored(notebook, monkeypatch):
    monkeypatch.setattr(notebooks_module, "FRAME_STORE_SECONDS", 0.3, raising=False)
    updates = [display(str(n), "a", "update_display_data") for n in range(200)]
    run = await notebook.start([display("0", "a"), *updates], hang=True)
    await notebook.started(run)
    # A reload while the cell still runs reads the newest frame from Core.
    for _ in range(300):
        if shown(["199"], await notebook.ledger(run)):
            break
        await asyncio.sleep(0.02)
    assert shown(["199"], await notebook.ledger(run))
    assert len(await notebook.ledger(run)) < 20
    await notebook.service.restart(
        notebook.project.id, "a.ipynb", end_running_cells=True
    )
    _ended, outputs = await notebook.finish(run)
    assert outputs[0]["data"]["text/plain"] == "199"

    for wait in (True, False):
        frames = [[clear(wait), text("log"), display(str(n))] for n in range(100)]
        run = await notebook.start([event for frame in frames for event in frame])
        _run, outputs = await notebook.finish(run)
        assert outputs[-1]["data"]["text/plain"] == "99"
        assert len(outputs) == 2
        stored = await notebook.ledger(run)
        assert shown(["log", "99"], stored)
        assert len(stored) < 40


async def test_printing_between_redraws_does_not_store_every_frame(notebook):
    updates = [
        event
        for n in range(1, 101)
        for event in (display(str(n), "a", "update_display_data"), text(f"{n};"))
    ]
    run = await notebook.start([display("0", "a"), *updates])
    _run, outputs = await notebook.finish(run)
    stored = await notebook.ledger(run)
    assert [event for event in stored if event["kind"] == "stream"] == updates[1::2]
    assert len(stored) - 100 < 20
    assert shown(["100", *[f"{n};" for n in range(1, 101)]], stored)
    assert len(outputs) == 101


@pytest.mark.parametrize("seed", range(40))
async def test_replaying_stored_events_gives_the_live_output(monkeypatch, seed):
    choose = random.Random(seed)
    monkeypatch.setattr(
        notebooks_module, "FRAME_STORE_SECONDS", choose.choice([0, 0.002, 60])
    )
    stored = []

    async def append_event(_run_id, _kind, payload):
        await asyncio.sleep(0)
        stored.append(payload)

    def fold(events):
        folded = notebooks_module.CellOutputs()
        for event in events:
            folded.apply(event)
        return folded.outputs

    ledger = notebooks_module.RunOutputLedger(
        SimpleNamespace(append_event=append_event), "run"
    )
    events = []
    for n in range(300):
        name = choose.choice(["a", "b", None])
        event = choose.choices(
            [
                text(str(n)),
                display(str(n), name),
                display(str(n), name or "c", "update_display_data"),
                clear(choose.random() < 0.5),
            ],
            [4, 2, 6, 1],
        )[0]
        events.append(event)
        await ledger.add(event)
        if choose.random() < 0.05:
            await asyncio.sleep(0.003)
    await ledger.close()
    assert fold(stored) == fold(events)
