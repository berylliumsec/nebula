"""Container kernels run this Core's worker, and an unchanged notebook is not re-sent."""

import asyncio
import hashlib
import json
import sys
from types import SimpleNamespace

import pytest

from nebula.v3 import notebooks as notebooks_module
from nebula.v3.api import create_app
from nebula.v3.automation_runtime import ContainerRuntimeSession
from nebula.v3.domain import AutomationProjectPolicy, Engagement
from nebula.v3.notebooks import NotebookRuntimeUnavailable, NotebookService
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import (
    AsyncTestClient as TestClient,
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

pytestmark = pytest.mark.anyio
IMAGE_WORKER = "/usr/local/lib/nebula-notebook-worker.py"


@pytest.fixture
async def docker_project(tmp_path, monkeypatch):
    monkeypatch.delenv("NEBULA_NOTEBOOK_RUNTIME_DIR", raising=False)
    # A container gets none of the caller's search path.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    # Stands in for "docker": runs what "exec" names with this Python.
    runtime = tmp_path / "container-runtime"
    runtime.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "assert sys.argv[1:4] == ['exec', '--interactive', 'kernels']\n"
        "os.execv(sys.executable, [sys.executable, *sys.argv[5:]])\n"
    )
    runtime.chmod(0o755)
    store = NebulaStore(tmp_path / "store.db")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = await store.create(
        Engagement(name="Notebook project", workspace_path=str(workspace))
    )
    policy = AutomationProjectPolicy(engagement_id=project.id, execution_mode="docker")
    environment = tmp_path / "environment"
    (environment / "bin").mkdir(parents=True)
    (environment / "bin/python").touch()
    (environment / "pyvenv.cfg").write_text("include-system-site-packages = true\n")

    async def answer(value):
        return value

    backend = ContainerRuntimeSession(
        runner=SimpleNamespace(_runtime_argv=lambda: [str(runtime)]),
        container_name="kernels",
        lease=None,
    )
    service = NotebookService(
        store=store,
        workspace_resolver=lambda _: workspace,
        automation_runtime=SimpleNamespace(
            runtime_info=lambda **_: answer(SimpleNamespace(ready=True)),
            session=lambda **_: answer(SimpleNamespace(id="session")),
            _sessions={"session": SimpleNamespace(backend=backend)},
            notebook_data_directory=lambda _: answer(environment),
        ),
        data_root=tmp_path / "data",
    )

    async def output():
        command = await service._worker_command(project.id, policy)
        process = await asyncio.create_subprocess_exec(
            *command, cwd=workspace, stdout=asyncio.subprocess.PIPE
        )
        stdout, _ = await process.communicate()
        return stdout.decode().strip()

    async def command():
        return await service._worker_command(project.id, policy)

    return SimpleNamespace(
        store=store,
        project=project,
        service=service,
        workspace=workspace,
        output=output,
        command=command,
    )


async def test_a_changed_worker_runs_without_a_new_image(
    docker_project, tmp_path, monkeypatch
):
    worker = tmp_path / "worker.py"
    monkeypatch.setattr(notebooks_module, "_source_worker", lambda: worker)
    # The project's own files must not stand in for what the worker imports.
    (docker_project.workspace / "json.py").write_text("raise SystemExit('shadowed')")
    for version in ("one", "two"):
        worker.write_text(
            f"import json\nif __name__ == '__main__':\n    print('{version}')\n"
        )
        assert await docker_project.output() == version

    worker.unlink()
    assert (await docker_project.command())[-1] == IMAGE_WORKER


async def test_a_packaged_worker_is_verified_before_it_is_sent(
    docker_project, tmp_path, monkeypatch
):
    runtime = tmp_path / "notebook-runtime"
    runtime.mkdir()
    source = b"print('packaged')\n"
    (runtime / "worker.py").write_bytes(source)
    (runtime / "nebula-notebook-runtime.json").write_text(
        json.dumps({"schema": 1, "worker_sha256": hashlib.sha256(source).hexdigest()})
    )
    monkeypatch.setenv("NEBULA_NOTEBOOK_RUNTIME_DIR", str(runtime))
    assert await docker_project.output() == "packaged"

    (runtime / "worker.py").write_text("print('altered')\n")
    with pytest.raises(NotebookRuntimeUnavailable, match="failed verification"):
        await docker_project.command()


async def test_an_open_notebook_reads_an_unchanged_file_once(
    docker_project, monkeypatch
):
    project = docker_project.project
    app = create_app(docker_project.store, auth_token="test-token")
    url = f"/api/v1/engagements/{project.id}/notebooks"
    headers = {"Authorization": "Bearer test-token"}
    file = docker_project.workspace / "open.ipynb"
    async with TestClient(app) as client:
        await client.post(url, headers=headers, json={"path": "open.ipynb"})
        params = {"path": "open.ipynb"}
        # A page from before this change sends no revision and gets the file.
        first = await client.get(url + "/file", headers=headers, params=params)
        assert first.status_code == 200
        shown = {
            **headers,
            "If-None-Match": f'"notebook-{first.json()["revision"]}"',
        }
        assert first.headers["etag"] == shown["If-None-Match"]
        unchanged = await client.get(url + "/file", headers=shown, params=params)
        assert (unchanged.status_code, unchanged.content) == (304, b"")

        document = json.loads(file.read_text())
        document["metadata"]["edited"] = True
        file.write_text(json.dumps(document))
        changed = await client.get(url + "/file", headers=shown, params=params)
        assert changed.status_code == 200
        assert changed.json()["document"]["metadata"]["edited"] is True

        file.unlink()
        gone = await client.get(url + "/file", headers=shown, params=params)
        assert gone.status_code >= 400
        assert "moved or deleted" in gone.json()["detail"]
