"""Paired browser acceptance against isolated workspace files and real Core."""

import asyncio
import os
import socket
import subprocess
import tempfile
from pathlib import Path

import uvicorn

from application_model_fixture import FixtureWorkspacePaths
from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import ChatSession, Engagement, ProviderProfile
from nebula.v3.storage import NebulaStore
from nebula.v3.workspace import WorkspaceService


def seed_workspace(workspace: Path) -> None:
    source = workspace / "ui" / "src"
    source.mkdir(parents=True)
    (source / "workspace.ts").write_text("export const workspaceMarker = 'base';\n")
    (source / "workspace.test.ts").write_text("export const sample = 'example';\n")
    (workspace / "README.md").write_text("# Workspace sample\n")
    (workspace / "__pycache__").mkdir()
    generated = workspace / ".agents" / "hooks" / "rule-guard-stop" / "__pycache__"
    generated.mkdir(parents=True)
    (generated / "run.cpython-311.pyc").write_bytes(b"\x00sample compiled file\x00")
    for args in (
        ["init", "--quiet", "--initial-branch=main"],
        ["add", "."],
        [
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "--no-verify",
            "-m",
            "Synthetic workspace",
        ],
    ):
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(workspace), *args],
            check=True,
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
    (source / "workspace.test.ts").write_text(
        "export const sample = 'working change';\n"
    )


async def main() -> None:
    port = int(os.environ.get("NEBULA_MODEL_TEST_PORT", "19468"))
    host = os.environ.get("NEBULA_MODEL_TEST_HOST", "127.0.0.1")
    with tempfile.TemporaryDirectory(prefix="nebula-workspace-editor-") as tmp:
        root = Path(tmp)
        store = NebulaStore(root / "core.db")
        artifacts = ArtifactStore(root / "artifacts")
        workspace = root / "project"
        seed_workspace(workspace)
        project = await store.create(
            Engagement(
                id="workspace-editor",
                name="Workspace editor",
                workspace_path=str(workspace),
            )
        )
        provider = await store.create(
            ProviderProfile(
                id="workspace-editor-provider",
                name="Inert file fixture",
                provider_type="openai",
                endpoint="http://127.0.0.1:9/v1",
                enabled=False,
                is_local=True,
                model_allowlist=["fixture"],
            )
        )
        await store.create(
            ChatSession(
                id="workspace-editor-chat",
                engagement_id=project.id,
                title="Workspace editor",
                model="fixture",
                provider_profile_id=provider.id,
            )
        )
        app = create_app(
            store,
            artifact_store=artifacts,
            workspace_service=WorkspaceService(
                store=store,
                artifact_store=artifacts,
                tool_platform=FixtureWorkspacePaths(root / "workspaces", store),
            ),
            auth_token="model-test-token",
            allow_insecure_device_pairing=True,
            static_dir=Path(__file__).resolve().parents[2] / "ui" / "dist",
        )
        listeners = []
        try:
            for address in dict.fromkeys(("127.0.0.1", host)):
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listeners.append(listener)
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((address, port))
                listener.set_inheritable(True)
            await uvicorn.Server(uvicorn.Config(app, host=host, port=port)).serve(
                sockets=listeners
            )
        finally:
            for listener in listeners:
                listener.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
