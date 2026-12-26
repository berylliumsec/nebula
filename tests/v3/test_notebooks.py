from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import hashlib
import importlib.util
import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.domain import (
    AutomationProjectPolicy,
    Engagement,
    McpServerProfile,
    NotebookRun,
)
from nebula.v3.mcp import McpProbeError, McpProbeService, resolve_mcp_profiles
from nebula.v3.notebook_mcp import NotebookMcpTools
from nebula.v3.notebooks import (
    NotebookConflict,
    NotebookRuntimeUnavailable,
    NotebookDocumentStore,
    NotebookPermissionRequired,
    NotebookService,
    NotebookWorkerConnection,
)
from nebula.v3.storage import NebulaStore
from nebula.v3.credentials import CredentialStore


def _policy_returning(policy):
    async def project_policy(self, _engagement_id):
        return policy

    return project_policy


async def _project(tmp_path):
    store = NebulaStore(tmp_path / "store.db")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = await store.create(
        Engagement(name="Notebook project", workspace_path=str(workspace))
    )
    notebooks = NotebookService(
        store=store,
        workspace_resolver=lambda _: workspace,
        automation_runtime=None,
        data_root=tmp_path / "data",
    )
    return store, project, notebooks


async def test_notebook_documents_are_atomic_and_reject_stale_cell_edits(tmp_path):
    store, project, notebooks = await _project(tmp_path)

    async def scenario():
        created = await notebooks.create(project.id, "research/quick.ipynb")
        assert created["document"]["cells"] == []
        first = await notebooks.upsert_cell(
            project.id,
            "research/quick.ipynb",
            cell_id=None,
            source="print(1)",
            expected_revision=created["revision"],
            expected_source_hash=None,
        )
        cell_id = first["cell_id"]
        with pytest.raises(NotebookConflict, match="changed"):
            await notebooks.upsert_cell(
                project.id,
                "research/quick.ipynb",
                cell_id=cell_id,
                source="print(2)",
                expected_revision=None,
                expected_source_hash="0" * 64,
            )
        previous = (await notebooks.read(project.id, "research/quick.ipynb"))[
            "document"
        ]
        previous["cells"][0]["outputs"] = [
            {"output_type": "stream", "name": "stdout", "text": "old result"}
        ]
        notebooks.documents._atomic_write(
            (await notebooks.documents.path(project.id, "research/quick.ipynb")),
            previous,
        )
        saved = await notebooks.upsert_cell(
            project.id,
            "research/quick.ipynb",
            cell_id=cell_id,
            source="print(3)",
            expected_revision=None,
            expected_source_hash=first["cell_revisions"][cell_id],
        )
        assert saved["document"]["cells"][0]["source"] == "print(3)"
        assert saved["document"]["cells"][0]["outputs"] == []
        with pytest.raises(Exception, match="escapes|project-relative"):
            (await notebooks.read(project.id, "../outside.ipynb"))

    (await scenario())


async def test_saving_a_notebook_keeps_its_mode_and_writes_through_a_link(tmp_path):
    _store, project, notebooks = await _project(tmp_path)
    workspace = tmp_path / "workspace"
    await notebooks.create(project.id, "research/real.ipynb")
    real = workspace / "research/real.ipynb"
    real.chmod(0o664)
    link = workspace / "linked.ipynb"
    link.symlink_to(real)

    opened = await notebooks.read(project.id, "linked.ipynb")
    await notebooks.upsert_cell(
        project.id,
        "linked.ipynb",
        cell_id=None,
        source="print(1)",
        expected_revision=opened["revision"],
        expected_source_hash=None,
    )

    assert link.is_symlink()
    assert json.loads(real.read_text())["cells"][0]["source"] == "print(1)"
    assert real.stat().st_mode & 0o777 == 0o664


async def test_a_link_redirected_during_a_save_cannot_write_outside(tmp_path):
    _store, project, notebooks = await _project(tmp_path)
    workspace = tmp_path / "workspace"
    await notebooks.create(project.id, "real.ipynb")
    outside = tmp_path / "outside.ipynb"
    outside.write_text("private")
    link = workspace / "linked.ipynb"
    link.symlink_to(workspace / "real.ipynb")

    checked = await notebooks.documents.path(project.id, "linked.ipynb")
    link.unlink()
    link.symlink_to(outside)
    notebooks.documents._atomic_write(checked, {"cells": []})

    assert outside.read_text() == "private"
    assert json.loads((workspace / "real.ipynb").read_text()) == {"cells": []}
    with pytest.raises(Exception, match="escapes"):
        await notebooks.documents.path(project.id, "linked.ipynb")


async def test_legacy_notebook_cells_get_stable_ids_without_writing_on_read(tmp_path):
    _, project, notebooks = await _project(tmp_path)
    path = tmp_path / "workspace" / "legacy.ipynb"
    original = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": ["A title"]},
            {
                "cell_type": "code",
                "metadata": {},
                "source": "print(1)",
                "outputs": [],
                "execution_count": None,
            },
            {
                "id": "existing",
                "cell_type": "code",
                "metadata": {},
                "source": "print(2)",
                "outputs": [],
                "execution_count": None,
            },
            {
                "id": "existing",
                "cell_type": "code",
                "metadata": {},
                "source": "print(3)",
                "outputs": [],
                "execution_count": None,
            },
        ],
    }
    raw = json.dumps(original).encode()
    path.write_bytes(raw)
    first = await notebooks.read(project.id, "legacy.ipynb")
    ids = [cell["id"] for cell in first["document"]["cells"]]
    assert len(set(ids)) == len(ids)
    assert ids[2] == "existing"
    assert [
        cell["id"]
        for cell in (await notebooks.read(project.id, "legacy.ipynb"))["document"][
            "cells"
        ]
    ] == ids
    assert first["revision"] == hashlib.sha256(raw).hexdigest()
    assert path.read_bytes() == raw

    async def save():
        return await notebooks.upsert_cell(
            project.id,
            "legacy.ipynb",
            cell_id=ids[1],
            source="print(4)",
            expected_revision=None,
            expected_source_hash=first["cell_revisions"][ids[1]],
        )

    saved = await save()
    assert [cell["id"] for cell in saved["document"]["cells"]] == ids
    assert [cell["id"] for cell in json.loads(path.read_bytes())["cells"]] == ids
    assert saved["document"]["cells"][1]["source"] == "print(4)"


async def test_notebook_inventory_does_not_block_core_and_coalesces_scans(
    tmp_path, monkeypatch
):
    _, project, notebooks = await _project(tmp_path)
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow_scan(root):
        calls.append(root)
        started.set()
        assert release.wait(2), "inventory was not released"
        return [{"path": "legacy.ipynb", "size": 1, "modified_at": "now"}]

    monkeypatch.setattr(notebooks.documents, "scan", slow_scan)

    async def scenario():
        first = asyncio.create_task(notebooks.list_async(project.id))
        try:
            assert await asyncio.wait_for(asyncio.to_thread(started.wait, 1), 1.5)
            second = asyncio.create_task(notebooks.list_async(project.id))
            # This runs on the same loop while the workspace walk is still busy.
            await asyncio.wait_for(asyncio.sleep(0.01), 0.5)
            assert not first.done()
        finally:
            release.set()
        assert (
            await asyncio.gather(first, second)
            == [
                [{"path": "legacy.ipynb", "size": 1, "modified_at": "now"}],
            ]
            * 2
        )
        assert len(calls) == 1
        await notebooks.list_async(project.id)
        assert len(calls) == 1
        await notebooks.list_async(project.id, refresh=True)
        assert len(calls) == 2

    (await scenario())


async def test_notebook_inventory_route_keeps_core_health_responsive(
    tmp_path, monkeypatch
):
    store, project, _ = await _project(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def slow_scan(root):
        started.set()
        assert release.wait(2), "inventory was not released"
        return []

    monkeypatch.setattr(NotebookDocumentStore, "scan", staticmethod(slow_scan))
    app = create_app(store, auth_token="test-token")

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer test-token"},
        ) as client:
            listing = asyncio.create_task(
                client.get(f"/api/v1/engagements/{project.id}/notebooks")
            )
            try:
                assert await asyncio.wait_for(asyncio.to_thread(started.wait, 1), 1.5)
                health = await asyncio.wait_for(client.get("/api/v1/health"), 0.5)
                assert health.status_code == 200
            finally:
                release.set()
            assert (await listing).status_code == 200

    (await scenario())


async def test_notebook_mcp_is_project_scoped_and_revocation_is_immediate(tmp_path):
    store, project, notebooks = await _project(tmp_path)
    other = await store.create(
        Engagement(name="Other project", workspace_path=str(tmp_path / "workspace"))
    )
    tools = NotebookMcpTools(store, notebooks)
    profile = await tools.register_profile(project.id)
    probe = McpProbeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path / "workspace",
    )
    probe.bind_notebooks(notebooks)
    assert (await resolve_mcp_profiles(store, [profile.id], engagement_id=project.id))[
        0
    ].id == profile.id
    with pytest.raises(McpProbeError, match="another project"):
        (await resolve_mcp_profiles(store, [profile.id], engagement_id=other.id))

    async def scenario():
        result = await probe.call_tool(
            profile, engagement_id=project.id, tool_name="list", arguments={}
        )
        assert result["structuredContent"] == []
        narrowed = await store.update(
            McpServerProfile,
            profile.id,
            {"disabled_tools": ["list"]},
            expected_revision=profile.revision,
        )
        with pytest.raises(McpProbeError, match="tool grant was revoked"):
            await probe.call_tool(
                profile, engagement_id=project.id, tool_name="list", arguments={}
            )
        (
            await store.update(
                McpServerProfile,
                profile.id,
                {"enabled": False},
                expected_revision=narrowed.revision,
            )
        )
        with pytest.raises(McpProbeError, match="revoked|disabled"):
            await probe.call_tool(
                profile, engagement_id=project.id, tool_name="list", arguments={}
            )

    (await scenario())


async def test_package_search_respects_project_network_policy(tmp_path):
    _, project, notebooks = await _project(tmp_path)
    policy = AutomationProjectPolicy(
        engagement_id=project.id,
        execution_mode="host",
        host_access_acknowledged=True,
        network_enabled=False,
    )
    notebooks.automation_runtime = type(
        "Runtime", (), {"project_policy": _policy_returning(policy)}
    )()

    async def scenario():
        await notebooks.create(project.id, "packages.ipynb")
        with pytest.raises(
            NotebookPermissionRequired, match="Enable project network access"
        ):
            await notebooks.search_package(project.id, "packages.ipynb", "numpy")

    (await scenario())


async def test_package_install_requires_host_consent(tmp_path):
    _, project, notebooks = await _project(tmp_path)
    policy = AutomationProjectPolicy(
        engagement_id=project.id,
        execution_mode="host",
        host_access_acknowledged=False,
        network_enabled=True,
    )
    notebooks.automation_runtime = type(
        "Runtime", (), {"project_policy": _policy_returning(policy)}
    )()

    async def scenario():
        await notebooks.create(project.id, "packages.ipynb")
        with pytest.raises(NotebookPermissionRequired, match="Acknowledge Host access"):
            await notebooks.install_package(project.id, "packages.ipynb", "numpy")

    (await scenario())


async def test_idle_notebook_worker_is_replaced_after_project_folder_relink(
    tmp_path, monkeypatch
):
    store, project, notebooks = await _project(tmp_path)
    old_folder = tmp_path / "workspace"
    new_folder = tmp_path / "new-workspace"
    new_folder.mkdir()

    async def resolve(engagement_id):
        return Path((await store.get(Engagement, engagement_id)).workspace_path)

    notebooks.documents.workspace_resolver = resolve
    policy = AutomationProjectPolicy(
        engagement_id=project.id,
        execution_mode="host",
        host_access_acknowledged=True,
    )
    notebooks.automation_runtime = type(
        "Runtime", (), {"project_policy": _policy_returning(policy)}
    )()
    launched: list[Path] = []

    async def command(*_args):
        return ["synthetic-worker"]

    async def launch(*_args, cwd: str, **_kwargs):
        launched.append(Path(cwd))
        return type("Process", (), {"returncode": None})()

    class Worker:
        def __init__(self, process, _on_event, *, workspace_path, **_kwargs):
            self.process = process
            self.workspace_path = workspace_path
            self.policy_revision = policy.revision
            self.restart_uncertain = False
            self.dead = False
            self.active_run = None
            self.instance_id = str(len(launched))
            self.generation = 1
            self.last_used = 0.0
            self.ready = asyncio.get_running_loop().create_future()
            self.ready.set_result("synthetic-worker")

        async def close(self):
            self.process.returncode = 0

    monkeypatch.setattr(notebooks, "_worker_command", command)
    monkeypatch.setattr("nebula.v3.notebooks.asyncio.create_subprocess_exec", launch)
    monkeypatch.setattr("nebula.v3.notebooks.NotebookWorkerConnection", Worker)

    async def scenario():
        await notebooks.create(project.id, "same.ipynb")
        (new_folder / "same.ipynb").write_bytes(
            (old_folder / "same.ipynb").read_bytes()
        )
        old_worker = await notebooks._worker(project.id, "same.ipynb")
        assert await notebooks._worker(project.id, "same.ipynb") is old_worker
        assert launched == [old_folder]
        (
            await store.relink_project_workspace(
                project.id, str(new_folder), expected_revision=project.revision
            )
        )
        assert (await notebooks.kernel_status(project.id, "same.ipynb"))[
            "state"
        ] == "absent"
        with pytest.raises(NotebookConflict, match="workspace changed"):
            await notebooks.restart(
                project.id,
                "same.ipynb",
                expected_instance_id=old_worker.instance_id,
            )
        new_worker = await notebooks._worker(project.id, "same.ipynb")
        assert new_worker is not old_worker
        assert old_worker.process.returncode == 0
        assert launched == [old_folder, new_folder]

    (await scenario())


async def test_run_replay_uses_an_ordered_sequence_cursor(tmp_path):
    store, project, notebooks = await _project(tmp_path)
    run = await store.create(
        NotebookRun(
            engagement_id=project.id,
            notebook_path="replay.ipynb",
            cell_id="cell",
            source_hash="a" * 64,
            execution_mode="host",
        )
    )
    for number in range(3):
        (await store.append_event(run.id, "notebook.output", {"text": str(number)}))
    first = await notebooks.run(run.id, engagement_id=project.id)
    assert [item["sequence"] for item in first["events"]] == [1, 2, 3]
    assert first["next_sequence"] == 3
    next_page = await notebooks.run(run.id, engagement_id=project.id, after_sequence=2)
    assert [item["payload"]["text"] for item in next_page["events"]] == ["2"]
    assert (await notebooks.run(run.id, engagement_id=project.id, after_sequence=3))[
        "events"
    ] == []


async def test_notebook_event_stream_authenticates_and_replays_in_order(tmp_path):
    store, project, _ = await _project(tmp_path)
    run = await store.create(
        NotebookRun(
            engagement_id=project.id,
            notebook_path="stream.ipynb",
            cell_id="cell",
            source_hash="a" * 64,
            execution_mode="host",
        )
    )
    (await store.append_event(run.id, "notebook.output", {"text": "first"}))
    (await store.append_event(run.id, "notebook.completed", {"status": "succeeded"}))
    (
        await store.update(
            NotebookRun, run.id, {"status": "succeeded"}, expected_revision=run.revision
        )
    )
    client = TestClient(create_app(store, auth_token="test-token"))
    url = f"/api/v1/engagements/{project.id}/notebooks/runs/{run.id}/events"
    assert (await client.get(url)).status_code == 401
    async with client.stream(
        "GET", url, headers={"Authorization": "Bearer test-token"}
    ) as response:
        assert response.status_code == 200
        frames = "".join([chunk async for chunk in response.aiter_text()])
    assert frames.index("id: 1") < frames.index("id: 2")
    assert "event: notebook" in frames
    assert '"text": "first"' in frames


async def test_notebook_event_stream_sends_every_page_of_a_finished_run(tmp_path):
    store, project, notebooks = await _project(tmp_path)
    run = await store.create(
        NotebookRun(
            engagement_id=project.id,
            notebook_path="stream.ipynb",
            cell_id="cell",
            source_hash="a" * 64,
            execution_mode="host",
            status="succeeded",
        )
    )
    for number in range(1100):
        await store.append_event(run.id, "notebook.output", {"text": str(number)})
    await store.append_event(run.id, "notebook.completed", {"status": "succeeded"})

    async with TestClient(create_app(store, auth_token="test-token")) as client:
        response = await client.get(
            f"/api/v1/engagements/{project.id}/notebooks/runs/{run.id}/events",
            headers={"Authorization": "Bearer test-token"},
        )
    sequences = [
        int(line.removeprefix("id: "))
        for line in response.text.splitlines()
        if line.startswith("id: ")
    ]
    assert sequences == list(range(1, 1102))
    assert "notebook.completed" in response.text

    first = await notebooks.wait_run(run.id, engagement_id=project.id)
    assert (first["next_sequence"], first["has_more"]) == (1000, True)
    rest = await notebooks.run(run.id, engagement_id=project.id, after_sequence=1000)
    assert (rest["next_sequence"], rest["has_more"]) == (1101, False)


async def test_recent_runs_are_not_hidden_by_another_notebooks_runs(tmp_path):
    store, project, notebooks = await _project(tmp_path)
    await notebooks.create(project.id, "quiet.ipynb")

    async def record(path: str) -> NotebookRun:
        return await store.create(
            NotebookRun(
                engagement_id=project.id,
                notebook_path=path,
                cell_id="cell",
                source_hash="a" * 64,
                execution_mode="host",
                status="succeeded",
            )
        )

    quiet = await record("quiet.ipynb")
    for _ in range(200):
        await record("busy.ipynb")
    runs = await notebooks.recent_runs(project.id, "quiet.ipynb")
    assert [run["id"] for run in runs] == [quiet.id]


async def test_mode_change_exposes_active_runs_and_waits_for_an_explicit_interrupt(
    tmp_path,
):
    store, project, notebooks = await _project(tmp_path)
    policy = AutomationProjectPolicy(engagement_id=project.id, execution_mode="docker")
    notebooks.automation_runtime = type(
        "Runtime", (), {"project_policy": _policy_returning(policy)}
    )()
    run = await store.create(
        NotebookRun(
            engagement_id=project.id,
            notebook_path="queued.ipynb",
            cell_id="cell",
            source_hash="a" * 64,
            execution_mode="docker",
        )
    )

    async def scenario():
        assert [item.id for item in (await notebooks.active_runs(project.id))] == [
            run.id
        ]
        with pytest.raises(NotebookConflict, match="interrupt it"):
            await notebooks.prepare_policy_change(project.id, "host")
        await notebooks.interrupt(run.id, engagement_id=project.id)
        assert (await notebooks.active_runs(project.id)) == []
        assert await notebooks.prepare_policy_change(project.id, "host") is True
        with pytest.raises(NotebookConflict, match="mode is changing"):
            await notebooks.start_run(project.id, "queued.ipynb", "cell")
        notebooks.finish_policy_change(project.id)

    (await scenario())


async def test_changed_settings_keep_the_container_of_a_running_notebook(tmp_path):
    _store, project, notebooks = await _project(tmp_path)
    policy = AutomationProjectPolicy(engagement_id=project.id, execution_mode="docker")
    closed = []

    class Restarted(Exception):
        """The shared container was replaced; the rest needs a real runtime."""

    class Runtime:
        async def close_session(self, session_id):
            closed.append(session_id)

        async def runtime_info(self, **_kwargs):
            raise Restarted

    notebooks.automation_runtime = Runtime()
    running = SimpleNamespace(active_run="run")
    notebooks.workers[(project.id, "running.ipynb")] = running
    notebooks._sessions[project.id] = ("shared", policy.revision - 1)

    with pytest.raises(NotebookConflict, match="another notebook"):
        await notebooks._worker_command(project.id, policy)
    assert closed == []

    running.active_run = None
    with pytest.raises(Restarted):
        await notebooks._worker_command(project.id, policy)
    assert closed == ["shared"]


async def test_an_environment_whose_build_was_cut_short_is_built_again(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("NEBULA_NOTEBOOK_RUNTIME_DIR", raising=False)
    _store, project, notebooks = await _project(tmp_path)
    builds = []

    async def build(command, timeout=120):
        builds.append(command)
        environment = Path(command[-1])
        (environment / "bin").mkdir(parents=True, exist_ok=True)
        (environment / "bin" / "python").touch()
        # What Python leaves behind when it is stopped while installing pip.
        setting = "false" if len(builds) == 1 else "true"
        (environment / "pyvenv.cfg").write_text(
            f"home = /usr/bin\ninclude-system-site-packages = {setting}\n"
        )
        if len(builds) == 1:
            raise NotebookRuntimeUnavailable("stopped")

    monkeypatch.setattr(notebooks, "_capture", build)
    with pytest.raises(NotebookRuntimeUnavailable, match="stopped"):
        await notebooks._host_environment(project.id)
    python, _worker, _uv = await notebooks._host_environment(project.id)
    assert len(builds) == 2
    assert "--clear" not in builds[1]
    # A finished environment is left alone.
    assert (await notebooks._host_environment(project.id))[0] == python
    assert len(builds) == 2


async def test_a_cell_result_outlives_a_failed_database_write(tmp_path, monkeypatch):
    store, project, notebooks = await _project(tmp_path)
    run = await store.create(
        NotebookRun(
            engagement_id=project.id,
            notebook_path="a.ipynb",
            cell_id="cell",
            source_hash="a" * 64,
            execution_mode="docker",
            status="running",
        )
    )
    update = store.update
    failures = 2

    async def flaky(*args, **kwargs):
        nonlocal failures
        if failures:
            failures -= 1
            raise OSError("synthetic: server closed the connection")
        return await update(*args, **kwargs)

    monkeypatch.setattr(store, "update", flaky)
    outcome = {"status": "succeeded", "detail": ""}
    await asyncio.wait_for(notebooks._save_outcome(run.id, outcome), timeout=10)
    assert (await store.get(NotebookRun, run.id)).status == "succeeded"
    # A run deleted with its project ends the wait.
    await asyncio.wait_for(notebooks._save_outcome("gone", outcome), timeout=5)


async def test_a_stopped_install_does_not_keep_running(tmp_path):
    _store, _project_, notebooks = await _project(tmp_path)
    pid = tmp_path / "pid"
    task = asyncio.create_task(
        notebooks._capture(["/bin/sh", "-c", f"echo $$ > {pid}; exec sleep 30"])
    )
    while not (pid.exists() and pid.read_text().strip()):
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


async def test_queued_interrupt_during_kernel_start_remains_interrupted(tmp_path):
    store, project, notebooks = await _project(tmp_path)
    policy = AutomationProjectPolicy(
        engagement_id=project.id,
        execution_mode="host",
        host_access_acknowledged=True,
    )
    notebooks.automation_runtime = type(
        "Runtime", (), {"project_policy": _policy_returning(policy)}
    )()

    async def scenario():
        created = await notebooks.create(project.id, "queued.ipynb")
        saved = await notebooks.upsert_cell(
            project.id,
            "queued.ipynb",
            cell_id=None,
            source="print(1)",
            expected_revision=created["revision"],
            expected_source_hash=None,
        )
        preparing = asyncio.Event()
        release = asyncio.Event()

        async def slow_worker(*_args):
            preparing.set()
            await release.wait()
            return object()

        notebooks._worker = slow_worker
        run = await notebooks.start_run(project.id, "queued.ipynb", saved["cell_id"])
        await asyncio.wait_for(preparing.wait(), timeout=5)
        await notebooks.interrupt(run.id, engagement_id=project.id)
        release.set()
        result = await notebooks.wait_run(run.id, engagement_id=project.id, timeout=5)
        assert result["run"]["status"] == "interrupted"
        assert (await store.get(NotebookRun, run.id)).status == "interrupted"
        assert [event["event_type"] for event in result["events"]].count(
            "notebook.completed"
        ) == 1

    (await scenario())


async def test_a_failed_read_ends_the_cell_and_the_queue_goes_on(tmp_path, monkeypatch):
    store, project, notebooks = await _project(tmp_path)
    policy = AutomationProjectPolicy(
        engagement_id=project.id,
        execution_mode="host",
        host_access_acknowledged=True,
    )
    notebooks.automation_runtime = type(
        "Runtime", (), {"project_policy": _policy_returning(policy)}
    )()

    class Worker:
        async def execute(self, _run_id, _source):
            return "succeeded"

    async def worker(*_args):
        return Worker()

    notebooks._worker = worker
    created = await notebooks.create(project.id, "read.ipynb")
    saved = await notebooks.upsert_cell(
        project.id,
        "read.ipynb",
        cell_id=None,
        source="print(1)",
        expected_revision=created["revision"],
        expected_source_hash=None,
    )
    get, failed = store.get, []

    async def flaky(model, *args, **kwargs):
        if model is NotebookRun and not failed:
            failed.append(True)
            raise OSError("synthetic outage")
        return await get(model, *args, **kwargs)

    monkeypatch.setattr(store, "get", flaky)
    runs = [
        await notebooks.start_run(project.id, "read.ipynb", saved["cell_id"])
        for _ in range(2)
    ]
    for run in runs:
        await asyncio.wait_for(notebooks._run_done[run.id].wait(), timeout=5)
    assert [(await get(NotebookRun, run.id)).status for run in runs] == [
        "failed",
        "succeeded",
    ]
    assert await notebooks.active_runs(project.id) == []


async def test_bundled_runtime_restages_when_only_the_worker_changes(tmp_path):
    _, _, notebooks = await _project(tmp_path)
    resource = tmp_path / "bundled-runtime"
    python = resource / "python" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"portable python")
    (resource / "uv").write_bytes(b"bundled uv")
    worker = resource / "worker.py"

    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def write_manifest(worker_source: bytes) -> None:
        worker.write_bytes(worker_source)
        (resource / "nebula-notebook-runtime.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "python_archive_sha256": "a" * 64,
                    "requirements_sha256": "b" * 64,
                    "executables": {
                        "python/bin/python3": digest(python.read_bytes()),
                        "uv": digest((resource / "uv").read_bytes()),
                    },
                    "worker_sha256": digest(worker_source),
                }
            )
        )

    async def scenario():
        write_manifest(b"worker v1")
        first = await notebooks._staged_runtime(resource)
        write_manifest(b"worker v2")
        second = await notebooks._staged_runtime(resource)
        assert first != second
        assert (first / "worker.py").read_bytes() == b"worker v1"
        assert (second / "worker.py").read_bytes() == b"worker v2"

    (await scenario())


@pytest.mark.skipif(
    importlib.util.find_spec("jupyter_client") is None,
    reason="Jupyter worker dependencies are staged only in the packaged runtime",
)
async def test_jupyter_worker_streams_and_reuses_a_kernel(tmp_path):
    worker_script = Path(__file__).resolve().parents[2] / "packaging/notebook/worker.py"

    async def scenario():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(worker_script),
            cwd=str(tmp_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        events = []
        worker = NotebookWorkerConnection(
            process,
            lambda run_id, event: events.append((run_id, event)),
            mode="host",
            policy_revision=1,
        )
        try:
            await asyncio.wait_for(worker.ready, timeout=30)
            assert (
                await asyncio.wait_for(
                    worker.execute("one", "value = 7\nprint(value)"), timeout=30
                )
                == "succeeded"
            )
            assert (
                await asyncio.wait_for(
                    worker.execute("two", "print(value + 1)"), timeout=30
                )
                == "succeeded"
            )
            assert any(
                item[0] == "one"
                and item[1]["kind"] == "stream"
                and "7" in item[1]["content"]["text"]
                for item in events
            )
            assert any(
                item[0] == "two"
                and item[1]["kind"] == "stream"
                and "8" in item[1]["content"]["text"]
                for item in events
            )
        finally:
            await worker.close()

    (await scenario())


pytestmark = pytest.mark.anyio
