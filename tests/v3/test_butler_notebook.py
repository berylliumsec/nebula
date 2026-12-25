"""Interactive Butler Notebook actions keep Core's project and grant boundaries."""

from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import gc
import json
from types import SimpleNamespace
import warnings

import pytest

from nebula.v3.artifacts import ArtifactStore
from nebula.v3.automation_runtime import AutomationRuntimeManager
from nebula.v3.butler_capabilities import ButlerCapabilities
from nebula.v3.domain import (
    AutomationProjectPolicy,
    Engagement,
    McpServerProfile,
    NotebookRun,
)
from nebula.v3.notebook_mcp import NotebookMcpTools
from nebula.v3 import notebooks as notebooks_module
from nebula.v3.notebooks import NotebookService
from nebula.v3.storage import ConflictError, NebulaStore
from nebula.v3.tools import CapabilityInputError, GuidedToolError


def _saved_policy(runtime):
    async def project_policy(_project_id):
        return runtime.policy

    return project_policy


async def _fixture(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    root = tmp_path / "selected"
    root.mkdir()
    foreign_root = tmp_path / "foreign"
    foreign_root.mkdir()
    selected = await store.create(Engagement(name="Selected", workspace_path=str(root)))
    foreign = await store.create(
        Engagement(name="Foreign", workspace_path=str(foreign_root))
    )
    notebooks = NotebookService(
        store=store,
        workspace_resolver=lambda project_id: (
            root if project_id == selected.id else foreign_root
        ),
        automation_runtime=None,
        data_root=tmp_path / "runtime",
    )
    profile = await NotebookMcpTools(store, notebooks).register_profile(selected.id)
    capabilities = await ButlerCapabilities.create(
        store,
        ArtifactStore(tmp_path / "artifacts"),
        selected.id,
        notebooks=notebooks,
    )
    return store, selected, foreign, notebooks, profile, capabilities


async def test_butler_notebook_pages_exact_cells_and_rejects_stale_edits(tmp_path):
    store, selected, foreign, notebooks, _, capabilities = await _fixture(tmp_path)

    async def invoke(name, arguments=None, *, change=False):
        return await capabilities.invoke(
            {"operation": f"nebula.notebook.{name}", "arguments": arguments or {}},
            change=change,
        )

    async def scenario():
        found = await capabilities.search({"query": "notebook cell"})
        assert any(
            row["operation"] == "nebula.notebook.edit_cell" for row in found["matches"]
        )
        assert (await capabilities.describe({"operation": "nebula.notebook.read"}))[
            "invoke_with"
        ] == "nebula.capabilities.read"
        assert (await capabilities.describe({"operation": "nebula.notebook.create"}))[
            "invoke_with"
        ] == "nebula.capabilities.change"
        created = await invoke("create", {"path": "research.ipynb"}, change=True)
        assert created["path"] == "research.ipynb"
        assert created["total_cells"] == 0
        with pytest.raises(Exception, match="already exists"):
            await invoke("create", {"path": "research.ipynb"}, change=True)
        revision = created["revision"]
        for index in range(22):
            saved = await invoke(
                "edit_cell",
                {
                    "path": "research.ipynb",
                    "source": "x" * 12_100 if index == 0 else f"print({index})",
                    "cell_type": "code",
                    "expected_revision": revision,
                },
                change=True,
            )
            revision = saved["revision"]
        listed = await invoke("list")
        assert [row["path"] for row in listed["notebooks"]] == ["research.ipynb"]
        await notebooks.create(foreign.id, "foreign.ipynb")
        assert "foreign.ipynb" not in [
            row["path"] for row in (await invoke("list"))["notebooks"]
        ]
        first = await invoke("read", {"path": "research.ipynb"})
        assert first["total_cells"] == 22
        assert len(first["cells"]) == 20
        assert first["next_offset"] == 20
        last = await invoke("read", {"path": "research.ipynb", "offset": 20})
        assert len(last["cells"]) == 2
        assert last["next_offset"] is None
        cell_id = first["cells"][0]["id"]
        source = await invoke("source", {"path": "research.ipynb", "cell_id": cell_id})
        assert len(source["source"]) == 12_000
        assert source["next_offset"] == 12_000
        assert (
            await invoke(
                "source",
                {"path": "research.ipynb", "cell_id": cell_id, "offset": 12_000},
            )
        )["source"] == "x" * 100
        with pytest.raises(Exception, match="changed"):
            await invoke(
                "edit_cell",
                {
                    "path": "research.ipynb",
                    "cell_id": cell_id,
                    "source": "overwritten",
                    "cell_type": "code",
                    "expected_source_hash": "0" * 64,
                },
                change=True,
            )
        assert (await invoke("source", {"path": "research.ipynb", "cell_id": cell_id}))[
            "source"
        ] == "x" * 12_000
        with pytest.raises(CapabilityInputError, match="invalid arguments"):
            await invoke("read", {"path": "../foreign/foreign.ipynb", "extra": True})
        with pytest.raises(Exception, match="project-relative|escapes"):
            await invoke("read", {"path": "../foreign/foreign.ipynb"})

    (await scenario())


async def test_butler_notebook_grant_revocation_blocks_next_action(tmp_path):
    store, selected, _, _, profile, capabilities = await _fixture(tmp_path)

    async def scenario():
        assert (
            await capabilities.invoke(
                {"operation": "nebula.notebook.list", "arguments": {}}, change=False
            )
        )["notebooks"] == []
        (
            await store.update(
                McpServerProfile,
                profile.id,
                {"enabled": False},
                expected_revision=profile.revision,
            )
        )
        with pytest.raises(GuidedToolError, match="revoked"):
            await capabilities.invoke(
                {
                    "operation": "nebula.notebook.create",
                    "arguments": {"path": "blocked.ipynb"},
                },
                change=True,
            )
        assert not (tmp_path / "selected" / "blocked.ipynb").exists()

    (await scenario())


async def test_butler_file_index_handoff_keeps_host_path_on_requesting_browser(
    tmp_path,
):
    store, selected, _, notebooks, profile, capabilities = await _fixture(tmp_path)

    async def invoke(name, arguments=None, *, change=False):
        return await capabilities.invoke(
            {"operation": f"nebula.notebook.{name}", "arguments": arguments or {}},
            change=change,
        )

    async def scenario():
        found = await capabilities.search({"query": "connect notebook file index"})
        assert any(
            row["operation"] == "nebula.notebook.connect_file_index"
            for row in found["matches"]
        )
        assert (
            await capabilities.describe(
                {"operation": "nebula.notebook.file_index_status"}
            )
        )["invoke_with"] == "nebula.capabilities.read"
        assert (
            await capabilities.describe(
                {"operation": "nebula.notebook.connect_file_index"}
            )
        )["invoke_with"] == "nebula.capabilities.change"
        initial = await invoke("file_index_status")
        assert initial == {
            "configured": False,
            "state": "none",
            "project_revision": selected.revision,
            "butler_operation": "nebula.notebook.file_index_status",
            "butler_project_id": selected.id,
        }
        with pytest.raises(ValueError, match="No file index"):
            await invoke(
                "remove_file_index",
                {"expected_project_revision": selected.revision},
                change=True,
            )
        pending = await invoke(
            "connect_file_index",
            {"expected_project_revision": selected.revision},
            change=True,
        )
        assert pending == {
            "state": "pending_browser_apply",
            "client_action": {
                "kind": "notebook_index_connect",
                "project_id": selected.id,
                "expected_project_revision": selected.revision,
            },
            "butler_operation": "nebula.notebook.connect_file_index",
            "butler_project_id": selected.id,
        }
        changed = await store.update(
            Engagement,
            selected.id,
            {"metadata": {"notebook_file_index": "/private/host/inventory.db"}},
            expected_revision=selected.revision,
        )
        notebooks._index_errors[selected.id] = (
            "Cannot read /private/host/inventory.db on the Nebula host"
        )
        direct = await NotebookMcpTools(store, notebooks).call_tool(
            selected.id, "file_index_status", {}
        )
        assert direct["structuredContent"] == {
            "configured": True,
            "state": "fallback",
            "project_revision": changed.revision,
        }
        assert "/private/host" not in json.dumps(direct)
        with pytest.raises(ValueError, match="Project changed"):
            await invoke(
                "connect_file_index",
                {"expected_project_revision": selected.revision},
                change=True,
            )
        status = await invoke("file_index_status")
        assert status == {
            "configured": True,
            "state": "fallback",
            "project_revision": changed.revision,
            "butler_operation": "nebula.notebook.file_index_status",
            "butler_project_id": selected.id,
        }
        removal = await invoke(
            "remove_file_index",
            {"expected_project_revision": changed.revision},
            change=True,
        )
        assert removal["client_action"]["kind"] == "notebook_index_remove"
        assert "/private/host" not in json.dumps([status, pending, removal])
        (
            await store.update(
                McpServerProfile,
                profile.id,
                {"enabled": False},
                expected_revision=profile.revision,
            )
        )
        with pytest.raises(GuidedToolError, match="revoked"):
            await invoke("file_index_status")

    (await scenario())


async def test_butler_notebook_package_lookup_requires_policy_and_excludes_unverified_changes(
    tmp_path,
):
    _, selected, _, notebooks, _, capabilities = await _fixture(tmp_path)
    runtime = SimpleNamespace(
        policy=AutomationProjectPolicy(
            engagement_id=selected.id,
            execution_mode="host",
            host_access_acknowledged=False,
            network_enabled=False,
        )
    )
    runtime.project_policy = _saved_policy(runtime)
    notebooks.automation_runtime = runtime

    async def invoke(name, arguments, *, change=False):
        return await capabilities.invoke(
            {"operation": f"nebula.notebook.{name}", "arguments": arguments},
            change=change,
        )

    async def scenario():
        created = await invoke("create", {"path": "policy.ipynb"}, change=True)
        saved = await invoke(
            "edit_cell",
            {
                "path": "policy.ipynb",
                "source": "print(42)",
                "cell_type": "code",
                "expected_revision": created["revision"],
            },
            change=True,
        )
        assert (await invoke("status", {}))["consent_required"] is True
        for operation in ("execute", "interrupt"):
            assert (
                await capabilities.describe(
                    {"operation": f"nebula.notebook.{operation}"}
                )
            )["invoke_with"] == "nebula.capabilities.change"
        for operation in ("restart", "install_package"):
            assert (
                await capabilities.describe(
                    {"operation": f"nebula.notebook.{operation}"}
                )
            )["invoke_with"] == "nebula.capabilities.change"
        for operation in ("kernel_status", "installed_package"):
            assert (
                await capabilities.describe(
                    {"operation": f"nebula.notebook.{operation}"}
                )
            )["invoke_with"] == "nebula.capabilities.read"
        with pytest.raises(GuidedToolError) as execution_consent:
            await invoke(
                "execute",
                {
                    "path": "policy.ipynb",
                    "cell_id": saved["cell_id"],
                    "expected_source_hash": saved["cells"][0]["source_hash"],
                },
                change=True,
            )
        assert execution_consent.value.code == "notebook.permission_required"
        assert (await invoke("recent_runs", {"path": "policy.ipynb"}))["runs"] == []
        assert (
            await capabilities.describe({"operation": "nebula.notebook.search_package"})
        )["invoke_with"] == "nebula.capabilities.read"
        with pytest.raises(GuidedToolError) as consent:
            await invoke("search_package", {"path": "policy.ipynb", "name": "colorama"})
        assert consent.value.code == "notebook.permission_required"
        runtime.policy = runtime.policy.model_copy(
            update={"host_access_acknowledged": True}
        )
        with pytest.raises(GuidedToolError) as network:
            await invoke("search_package", {"path": "policy.ipynb", "name": "colorama"})
        assert network.value.code == "notebook.permission_required"
        assert "network" in str(network.value).lower()

    (await scenario())


async def test_butler_notebook_restart_reports_absence_and_requires_current_idle_kernel(
    tmp_path,
):
    store, selected, _, notebooks, profile, capabilities = await _fixture(tmp_path)
    runtime = SimpleNamespace(
        policy=AutomationProjectPolicy(
            engagement_id=selected.id,
            execution_mode="host",
            host_access_acknowledged=True,
        )
    )
    runtime.project_policy = _saved_policy(runtime)
    notebooks.automation_runtime = runtime
    commands: list[str] = []

    async def command(operation: str) -> None:
        commands.append(operation)

    async def invoke(name, arguments, *, change=False):
        return await capabilities.invoke(
            {"operation": f"nebula.notebook.{name}", "arguments": arguments},
            change=change,
        )

    async def scenario():
        await invoke("create", {"path": "kernel.ipynb"}, change=True)
        mcp = NotebookMcpTools(store, notebooks)
        absent = await mcp.call_tool(selected.id, "restart", {"path": "kernel.ipynb"})
        assert absent["structuredContent"]["restarted"] is False
        assert absent["structuredContent"]["state"] == "absent"
        with pytest.raises(GuidedToolError, match="absent"):
            await invoke(
                "restart",
                {
                    "path": "kernel.ipynb",
                    "expected_instance_id": "a" * 32,
                    "expected_generation": 1,
                },
                change=True,
            )
        worker = SimpleNamespace(
            process=SimpleNamespace(returncode=None),
            instance_id="a" * 32,
            generation=1,
            restart_uncertain=False,
            dead=False,
            active_run=None,
            policy_revision=runtime.policy.revision,
            workspace_path=(await notebooks._workspace_path(selected.id)),
            command=command,
        )
        notebooks.workers[(selected.id, "kernel.ipynb")] = worker
        notebooks._package_changes.add(selected.id)
        with pytest.raises(GuidedToolError, match="packages are changing"):
            await invoke(
                "restart",
                {
                    "path": "kernel.ipynb",
                    "expected_instance_id": worker.instance_id,
                    "expected_generation": 1,
                },
                change=True,
            )
        notebooks._package_changes.discard(selected.id)
        current = await invoke("kernel_status", {"path": "kernel.ipynb"})
        assert current["state"] == "idle"
        assert current["instance_id"] == worker.instance_id
        with pytest.raises(GuidedToolError, match="identity changed"):
            await invoke(
                "restart",
                {
                    "path": "kernel.ipynb",
                    "expected_instance_id": worker.instance_id,
                    "expected_generation": 2,
                },
                change=True,
            )
        queued = await store.create(
            NotebookRun(
                engagement_id=selected.id,
                notebook_path="kernel.ipynb",
                cell_id="cell",
                source_hash="a" * 64,
                execution_mode="host",
            )
        )
        with pytest.raises(GuidedToolError, match="running or queued"):
            await invoke(
                "restart",
                {
                    "path": "kernel.ipynb",
                    "expected_instance_id": worker.instance_id,
                    "expected_generation": 1,
                },
                change=True,
            )
        (
            await store.update(
                NotebookRun,
                queued.id,
                {"status": "interrupted"},
                expected_revision=queued.revision,
            )
        )
        restarted = await invoke(
            "restart",
            {
                "path": "kernel.ipynb",
                "expected_instance_id": worker.instance_id,
                "expected_generation": 1,
            },
            change=True,
        )
        assert restarted["restarted"] is True
        assert restarted["previous_generation"] == 1
        assert restarted["generation"] == 2
        assert commands == ["restart"]
        with pytest.raises(GuidedToolError, match="identity changed"):
            await invoke(
                "restart",
                {
                    "path": "kernel.ipynb",
                    "expected_instance_id": worker.instance_id,
                    "expected_generation": 1,
                },
                change=True,
            )
        (
            await store.update(
                McpServerProfile,
                profile.id,
                {"enabled": False},
                expected_revision=(
                    await store.get(McpServerProfile, profile.id)
                ).revision,
            )
        )
        with pytest.raises(GuidedToolError, match="revoked"):
            await invoke("kernel_status", {"path": "kernel.ipynb"})

    (await scenario())


async def test_butler_notebook_package_install_requires_pin_and_observed_version(
    tmp_path,
):
    _, selected, _, notebooks, _, capabilities = await _fixture(tmp_path)
    runtime = SimpleNamespace(
        policy=AutomationProjectPolicy(
            engagement_id=selected.id,
            execution_mode="host",
            host_access_acknowledged=True,
            network_enabled=False,
        )
    )
    runtime.project_policy = _saved_policy(runtime)
    notebooks.automation_runtime = runtime
    observed_versions: list[str | None] = [None, "1.0.0"]
    commands: list[list[str]] = []

    async def installed_package(_project: str, _path: str, name: str):
        version = observed_versions.pop(0)
        return {"name": name, "installed": version is not None, "version": version}

    async def environment(_project: str):
        return tmp_path / "python", tmp_path / "worker", tmp_path / "uv"

    async def capture(command: list[str], timeout: float = 120):
        commands.append(command)
        return "Installed fixture"

    notebooks.installed_package = installed_package
    notebooks._host_environment = environment
    notebooks._capture = capture

    async def invoke(name, arguments, *, change=False):
        return await capabilities.invoke(
            {"operation": f"nebula.notebook.{name}", "arguments": arguments},
            change=change,
        )

    async def scenario():
        await invoke("create", {"path": "packages.ipynb"}, change=True)
        notebooks._restarting.add((selected.id, "packages.ipynb"))
        with pytest.raises(GuidedToolError, match="kernel is restarting"):
            await invoke(
                "install_package",
                {"path": "packages.ipynb", "requirement": "nebula-fixture==1.0.0"},
                change=True,
            )
        notebooks._restarting.discard((selected.id, "packages.ipynb"))
        with pytest.raises(CapabilityInputError, match="invalid arguments"):
            await invoke(
                "install_package",
                {"path": "packages.ipynb", "requirement": "nebula-fixture"},
                change=True,
            )
        installed = await invoke(
            "install_package",
            {"path": "packages.ipynb", "requirement": "nebula-fixture==1.0.0"},
            change=True,
        )
        assert installed["installed"] is True
        assert installed["version"] == "1.0.0"
        assert installed["already_present"] is False
        assert commands[0][-2:] == ["--offline", "nebula-fixture==1.0.0"]
        observed_versions.append("1.0.0")
        repeated = await invoke(
            "install_package",
            {"path": "packages.ipynb", "requirement": "nebula-fixture==1.0.0"},
            change=True,
        )
        assert repeated["already_present"] is True
        assert len(commands) == 1
        observed_versions.extend(["1.0.0", "2.0.0"])
        with pytest.raises(GuidedToolError, match="version differs"):
            await invoke(
                "install_package",
                {"path": "packages.ipynb", "requirement": "nebula-fixture==3.0.0"},
                change=True,
            )
        assert len(commands) == 2

    (await scenario())


async def test_docker_package_read_is_unknown_until_persisted_environment_is_mounted(
    tmp_path, monkeypatch
):
    _, selected, _, notebooks, _, _ = await _fixture(tmp_path)
    policy = AutomationProjectPolicy(
        engagement_id=selected.id,
        execution_mode="docker",
        network_enabled=False,
    )
    backend = SimpleNamespace(
        runner=SimpleNamespace(_runtime_argv=lambda: ["docker"]),
        container_name="synthetic-notebook-container",
        network_enabled=False,
    )
    runtime = SimpleNamespace(
        policy=policy,
        _sessions={"renewed": SimpleNamespace(backend=backend)},
    )
    runtime.project_policy = _saved_policy(runtime)
    notebooks.automation_runtime = runtime
    monkeypatch.setattr(notebooks_module, "ContainerRuntimeSession", SimpleNamespace)
    commands: list[list[str]] = []

    async def renew_session(project_id: str, current_policy: AutomationProjectPolicy):
        notebooks._sessions[project_id] = ("renewed", current_policy.revision)
        return ["synthetic-worker"]

    async def capture(command: list[str], timeout: float = 120):
        commands.append(command)
        assert "pip" not in command, "an installed exact pin must not be reinstalled"
        return json.dumps({"installed": True, "version": "1.0.0"})

    notebooks._worker_command = renew_session
    notebooks._capture = capture

    async def scenario():
        await notebooks.create(selected.id, "persisted.ipynb")
        before = await notebooks.installed_package(
            selected.id, "persisted.ipynb", "nebula-fixture"
        )
        assert before["installed"] is None
        assert before["environment_ready"] is False
        result = await notebooks.install_package(
            selected.id, "persisted.ipynb", "nebula-fixture==1.0.0"
        )
        assert result["already_present"] is True
        assert result["version"] == "1.0.0"
        assert len(commands) == 1
        assert commands[0][-1] == "nebula-fixture"

    (await scenario())


async def test_butler_notebook_runs_exact_source_and_reads_back_interruption(tmp_path):
    store, selected, foreign, notebooks, _, capabilities = await _fixture(tmp_path)
    runtime = SimpleNamespace(
        policy=AutomationProjectPolicy(
            engagement_id=selected.id,
            execution_mode="host",
            host_access_acknowledged=True,
            network_enabled=False,
        )
    )
    runtime.project_policy = _saved_policy(runtime)
    notebooks.automation_runtime = runtime

    async def invoke(name, arguments=None, *, change=False):
        return await capabilities.invoke(
            {"operation": f"nebula.notebook.{name}", "arguments": arguments or {}},
            change=change,
        )

    async def scenario():
        created = await invoke("create", {"path": "exact.ipynb"}, change=True)
        saved = await invoke(
            "edit_cell",
            {
                "path": "exact.ipynb",
                "source": "print(42)",
                "cell_type": "code",
                "expected_revision": created["revision"],
            },
            change=True,
        )
        cell_id = saved["cell_id"]
        source_hash = saved["cells"][0]["source_hash"]
        assert (await capabilities.describe({"operation": "nebula.notebook.execute"}))[
            "invoke_with"
        ] == "nebula.capabilities.change"
        with pytest.raises(CapabilityInputError, match="invalid arguments"):
            await invoke(
                "execute", {"path": "exact.ipynb", "cell_id": cell_id}, change=True
            )
        with pytest.raises(GuidedToolError) as stale:
            await invoke(
                "execute",
                {
                    "path": "exact.ipynb",
                    "cell_id": cell_id,
                    "expected_source_hash": "0" * 64,
                },
                change=True,
            )
        assert stale.value.code == "notebook.conflict"
        assert (await invoke("recent_runs", {"path": "exact.ipynb"}))["runs"] == []

        preparing = asyncio.Event()
        release = asyncio.Event()

        async def slow_worker(*_args):
            preparing.set()
            await release.wait()
            return object()

        notebooks._worker = slow_worker
        queued = await invoke(
            "execute",
            {
                "path": "exact.ipynb",
                "cell_id": cell_id,
                "expected_source_hash": source_hash,
            },
            change=True,
        )
        run_id = queued["run"]["id"]
        assert queued["run"]["source_hash"] == source_hash
        assert queued["run"]["status"] == "queued"
        assert (await invoke("recent_runs", {"path": "exact.ipynb"}))["runs"][0][
            "id"
        ] == run_id
        await asyncio.wait_for(preparing.wait(), timeout=5)
        interrupted = await invoke("interrupt", {"run_id": run_id}, change=True)
        assert interrupted["run"]["status"] == "interrupted"
        release.set()
        observed = await invoke("wait", {"run_id": run_id, "timeout": 5})
        assert observed["run"]["status"] == "interrupted"
        events = (await notebooks.run(run_id, engagement_id=selected.id))["events"]
        assert [event["event_type"] for event in events].count(
            "notebook.completed"
        ) == 1
        foreign_run = await store.create(
            NotebookRun(
                engagement_id=foreign.id,
                notebook_path="foreign.ipynb",
                cell_id="other",
                source_hash="a" * 64,
                execution_mode="host",
            )
        )
        with pytest.raises(GuidedToolError):
            await invoke("run", {"run_id": foreign_run.id})

    (await scenario())


async def _settings_fixture(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    root = tmp_path / "selected"
    root.mkdir()
    selected = await store.create(Engagement(name="Selected", workspace_path=str(root)))
    artifacts = ArtifactStore(tmp_path / "artifacts")

    async def no_execution(_launch):
        raise AssertionError("notebook settings must not start a command session")

    runtime = AutomationRuntimeManager(
        store=store,
        artifact_store=artifacts,
        data_root=tmp_path / "runtime",
        workspace_resolver=lambda _: root,
        runtime_image="registry.invalid/nebula-automation@sha256:" + "a" * 64,
        session_factory=no_execution,
    )
    notebooks = NotebookService(
        store=store,
        workspace_resolver=lambda _: root,
        automation_runtime=runtime,
        data_root=tmp_path / "runtime",
    )
    capabilities = await ButlerCapabilities.create(
        store, artifacts, selected.id, notebooks=notebooks
    )

    async def set_notebook(arguments):
        return await capabilities.invoke(
            {"operation": "nebula.settings.set_notebook", "arguments": arguments},
            change=True,
        )

    return store, selected, runtime, set_notebook


def _unawaited(caught):
    return [
        str(item.message)
        for item in caught
        if issubclass(item.category, RuntimeWarning)
        and "never awaited" in str(item.message)
    ]


async def test_butler_notebook_settings_save_and_read_back_from_core(tmp_path):
    store, selected, runtime, set_notebook = await _settings_fixture(tmp_path)

    async def scenario():
        before = await runtime.project_policy(selected.id)
        assert (before.execution_mode, before.network_enabled) == ("docker", True)

        network = await set_notebook({"network_enabled": False})
        saved = await runtime.project_policy(selected.id)
        assert saved.network_enabled is False
        assert saved.revision > before.revision
        assert network["saved"] is True
        assert network["network_enabled"] is False
        assert network["revision"] == saved.revision

        with pytest.raises(ValueError, match="acknowledgement"):
            await set_notebook({"mode": "host"})
        assert (await runtime.project_policy(selected.id)).execution_mode == "docker"

        # The operator gives the one-time Host consent in Project settings.
        consented = await runtime.update_project_policy(
            selected.id,
            approval_policy=saved.approval_policy,
            network_enabled=saved.network_enabled,
            runner_profile_id=saved.runner_profile_id,
            max_timeout_ms=saved.max_timeout_ms,
            host_access_acknowledged=True,
            expected_revision=saved.revision,
        )
        host = await set_notebook({"mode": "host"})
        assert host["mode"] == "host"
        assert (await runtime.project_policy(selected.id)).execution_mode == "host"
        # A finished mode change releases notebook admission, so the operator
        # can switch back without restarting Core.
        docker = await set_notebook({"mode": "docker"})
        stored = await runtime.project_policy(selected.id)
        assert docker["mode"] == stored.execution_mode == "docker"
        assert stored.host_access_acknowledged is True
        assert stored.network_enabled is False
        assert stored.revision > consented.revision

        granted = await set_notebook({"mcp_enabled": True})
        profile = await NotebookMcpTools.ensure_profile(store, selected.id)
        assert granted["mcp_enabled"] is profile.enabled is True

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        (await scenario())
        gc.collect()
    assert _unawaited(caught) == []


async def test_butler_notebook_mode_change_refused_by_core_releases_admission(
    tmp_path, monkeypatch
):
    _, selected, runtime, set_notebook = await _settings_fixture(tmp_path)

    async def scenario():
        current = await runtime.project_policy(selected.id)
        await runtime.update_project_policy(
            selected.id,
            approval_policy=current.approval_policy,
            network_enabled=current.network_enabled,
            runner_profile_id=current.runner_profile_id,
            max_timeout_ms=current.max_timeout_ms,
            host_access_acknowledged=True,
            expected_revision=current.revision,
        )
        original = runtime.update_project_policy
        refusals = []

        async def refuse_once(*args, **kwargs):
            if not refusals:
                refusals.append(kwargs["execution_mode"])
                raise ConflictError("policy changed; refresh and retry")
            return await original(*args, **kwargs)

        monkeypatch.setattr(runtime, "update_project_policy", refuse_once)
        with pytest.raises(ConflictError):
            await set_notebook({"mode": "host"})
        assert refusals == ["host"]
        assert (await runtime.project_policy(selected.id)).execution_mode == "docker"
        # The refused change must not leave the project's notebooks paused
        # behind "Project mode is changing" until Core restarts.
        retried = await set_notebook({"mode": "host"})
        assert retried["mode"] == "host"
        assert (await runtime.project_policy(selected.id)).execution_mode == "host"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        (await scenario())
        gc.collect()
    assert _unawaited(caught) == []


pytestmark = pytest.mark.anyio
