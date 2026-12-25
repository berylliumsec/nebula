from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import os
import shutil

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.chat import ChatService
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.domain import (
    ChatGoalStatus,
    ChatSession,
    Engagement,
    NativeCheckpoint,
    ProviderProfile,
)
from nebula.v3.native_checkpoints import (
    MAX_CHECKPOINT_FILE_BYTES,
    NativeCheckpointError,
    NativeCheckpointService,
)
from nebula.v3.storage import ConflictError, NebulaStore


async def test_checkpoint_restore_rejects_later_edits(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "notes.md"
    target.write_text("original\n", encoding="utf-8")
    store = NebulaStore(tmp_path / "checkpoints.db")
    (
        await store.create(
            Engagement(id="project", name="Project", workspace_path=str(workspace))
        )
    )
    (
        await store.create(
            ProviderProfile(
                id="provider", name="Provider", provider_type="vllm", is_local=True
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Checkpoint chat",
                provider_profile_id="provider",
                model="model",
            )
        )
    )
    service = NativeCheckpointService(store, lambda _: workspace)
    checkpoint = await service.capture(
        "session", label="Before edits", paths=["notes.md"]
    )
    preview = await service.preview(checkpoint.id)
    assert [item.status for item in preview] == ["unchanged"]
    target.write_text("operator edit\n", encoding="utf-8")
    assert [item.status for item in (await service.preview(checkpoint.id))] == [
        "conflict"
    ]
    with pytest.raises(ConflictError, match="later edits conflict"):
        (await service.restore(checkpoint.id))
    assert target.read_text(encoding="utf-8") == "operator edit\n"


async def test_checkpoint_capture_rejection_leaves_no_partial_files(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "notes.md").write_text("original\n", encoding="utf-8")
    (workspace / "dump.bin").write_bytes(b"\0" * (MAX_CHECKPOINT_FILE_BYTES + 1))
    store = NebulaStore(tmp_path / "checkpoints.db")
    (
        await store.create(
            Engagement(id="project", name="Project", workspace_path=str(workspace))
        )
    )
    (
        await store.create(
            ProviderProfile(
                id="provider", name="Provider", provider_type="vllm", is_local=True
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Checkpoint chat",
                provider_profile_id="provider",
                model="model",
            )
        )
    )
    service = NativeCheckpointService(store, lambda _: workspace)

    with pytest.raises(NativeCheckpointError, match="exceeds"):
        (
            await service.capture(
                "session", label="Partial", paths=["notes.md", "dump.bin"]
            )
        )

    checkpoints = workspace / ".agents" / "checkpoints"
    assert not checkpoints.exists() or list(checkpoints.iterdir()) == []
    assert (await store.list_entities(NativeCheckpoint)) == []

    checkpoint = await service.capture("session", label="Complete", paths=["notes.md"])
    assert [path.name for path in checkpoints.iterdir()] == [checkpoint.id]
    assert (checkpoints / checkpoint.id / "notes.md").read_bytes() == b"original\n"


async def test_fork_copies_goal_as_independent_draft_without_running_state(tmp_path):
    store = NebulaStore(tmp_path / "fork-goal.db")
    (await store.create(Engagement(id="project", name="Project")))
    (
        await store.create(
            ProviderProfile(
                id="provider", name="Provider", provider_type="vllm", is_local=True
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Source",
                provider_profile_id="provider",
                model="model",
            )
        )
    )
    from nebula.v3.domain import ChatMessage

    (
        await store.create(
            ChatMessage(
                id="msg-1",
                engagement_id="project",
                session_id="session",
                sequence=1,
                role="user",
                content="Start the work",
            )
        )
    )
    goals = ChatGoalService(store)
    created = await goals.create(
        "session",
        GoalCreate(
            objective="Parent objective",
            completion_criteria=["Done"],
            child_budget=1,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=created.revision, action="start")
    )
    fork = await ChatService(store).fork_session("session", through_message_id="msg-1")
    child = await goals.get(fork.id)
    assert child.status == ChatGoalStatus.DRAFT
    assert child.id != running.id
    assert child.linked_turn_ids == []
    assert child.usage.total_tokens == 0
    assert (await goals.get("session")).status == ChatGoalStatus.RUNNING


async def test_checkpoint_http_capture_uses_json_body(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "notes.md").write_text("original\n", encoding="utf-8")
    store = NebulaStore(tmp_path / "checkpoint-http.db")
    (
        await store.create(
            Engagement(id="project", name="Project", workspace_path=str(workspace))
        )
    )
    (
        await store.create(
            ProviderProfile(
                id="provider", name="Provider", provider_type="vllm", is_local=True
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Checkpoint chat",
                provider_profile_id="provider",
                model="model",
            )
        )
    )
    client = TestClient(create_app(store, auth_token="test-token"))
    captured = await client.post(
        "/api/v1/chat/sessions/session/checkpoints",
        headers={"Authorization": "Bearer test-token"},
        json={"label": "notes", "paths": ["notes.md"]},
    )
    assert captured.status_code == 200, captured.text
    assert captured.json()["label"] == "notes"


async def _checkpoint_fixture(tmp_path, workspace):
    store = NebulaStore(tmp_path / "checkpoints.db")
    (
        await store.create(
            Engagement(id="project", name="Project", workspace_path=str(workspace))
        )
    )
    (
        await store.create(
            ProviderProfile(
                id="provider", name="Provider", provider_type="vllm", is_local=True
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Checkpoint chat",
                provider_profile_id="provider",
                model="model",
            )
        )
    )
    return store


async def test_checkpoint_restore_never_writes_through_a_dangling_symlink(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = workspace / "notes.md"
    target.write_text("original\n", encoding="utf-8")
    store = await _checkpoint_fixture(tmp_path, workspace)
    service = NativeCheckpointService(store, lambda _: workspace)
    checkpoint = await service.capture("session", label="Before", paths=["notes.md"])

    target.unlink()
    os.symlink(outside / "victim.txt", target)

    assert [item.status for item in (await service.preview(checkpoint.id))] == [
        "conflict"
    ]
    with pytest.raises(ConflictError, match="later edits conflict"):
        (await service.restore(checkpoint.id))
    assert not (outside / "victim.txt").exists()
    assert target.is_symlink()


async def test_checkpoint_restore_never_writes_through_a_symlinked_parent(tmp_path):
    workspace = tmp_path / "project"
    (workspace / "docs").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "docs" / "notes.md").write_text("original\n", encoding="utf-8")
    store = await _checkpoint_fixture(tmp_path, workspace)
    service = NativeCheckpointService(store, lambda _: workspace)
    checkpoint = await service.capture(
        "session", label="Before", paths=["docs/notes.md"]
    )

    shutil.rmtree(workspace / "docs")
    os.symlink(outside, workspace / "docs")

    assert [item.status for item in (await service.preview(checkpoint.id))] == [
        "conflict"
    ]
    with pytest.raises(ConflictError, match="later edits conflict"):
        (await service.restore(checkpoint.id))
    assert list(outside.iterdir()) == []


async def test_checkpoint_restore_recreates_missing_files_and_directories(tmp_path):
    workspace = tmp_path / "project"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs" / "notes.md").write_text("original\n", encoding="utf-8")
    store = await _checkpoint_fixture(tmp_path, workspace)
    service = NativeCheckpointService(store, lambda _: workspace)
    checkpoint = await service.capture(
        "session", label="Before", paths=["docs/notes.md"]
    )

    shutil.rmtree(workspace / "docs")
    assert [item.status for item in (await service.preview(checkpoint.id))] == [
        "missing"
    ]

    restored = await service.restore(checkpoint.id)
    assert [item.status for item in restored] == ["unchanged"]
    assert (workspace / "docs" / "notes.md").read_bytes() == b"original\n"
    assert not (workspace / "docs" / "notes.md").is_symlink()
    assert not list((workspace / "docs").glob(".*"))


async def test_checkpoint_http_preview_maps_checkpoint_errors_to_409(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "notes.md").write_text("original\n", encoding="utf-8")
    store = await _checkpoint_fixture(tmp_path, workspace)
    client = TestClient(
        create_app(store, auth_token="test-token"), raise_server_exceptions=False
    )
    headers = {"Authorization": "Bearer test-token"}
    captured = await client.post(
        "/api/v1/chat/sessions/session/checkpoints",
        headers=headers,
        json={"label": "notes", "paths": ["notes.md"]},
    )
    assert captured.status_code == 200, captured.text

    def failing_preview(self, checkpoint_id):
        raise NativeCheckpointError(
            f"checkpoint path escapes the workspace: {checkpoint_id}"
        )

    monkeypatch.setattr(NativeCheckpointService, "preview", failing_preview)
    preview = await client.get(
        f"/api/v1/chat/checkpoints/{captured.json()['id']}/preview", headers=headers
    )
    assert preview.status_code == 409, preview.text
    assert "escapes the workspace" in preview.json()["detail"]


pytestmark = pytest.mark.anyio


async def test_checkpoint_restore_keeps_modes_and_leaves_unchanged_files_alone(
    tmp_path,
):
    workspace = tmp_path / "project"
    workspace.mkdir()
    script, key, kept = (workspace / name for name in ("run.sh", "key", "kept.sh"))
    for path, mode in ((script, 0o755), (key, 0o600), (kept, 0o755)):
        path.write_text(path.name, encoding="utf-8")
        path.chmod(mode)
    store = await _checkpoint_fixture(tmp_path, workspace)
    service = NativeCheckpointService(store, lambda _: workspace)
    checkpoint = await service.capture(
        "session", label="Before", paths=["run.sh", "key", "kept.sh"]
    )
    copy = workspace / ".agents" / "checkpoints" / checkpoint.id / "key"
    assert copy.stat().st_mode & 0o777 == 0o600
    before = kept.stat()
    script.unlink()
    key.unlink()

    assert {item.status for item in await service.restore(checkpoint.id)} == {
        "unchanged"
    }
    assert script.stat().st_mode & 0o777 == 0o755
    assert key.stat().st_mode & 0o777 == 0o600
    after = kept.stat()
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)

    # A checkpoint from a release that recorded no mode still restores.
    await store.update(
        NativeCheckpoint,
        checkpoint.id,
        {
            "files": [
                {name: value for name, value in item.items() if name != "mode"}
                for item in checkpoint.files
            ]
        },
    )
    script.unlink()
    await service.restore(checkpoint.id)
    assert script.read_text(encoding="utf-8") == "run.sh"
    assert kept.stat().st_mode & 0o777 == 0o755


async def test_checkpoint_through_a_symlinked_folder_restores_the_real_file(tmp_path):
    workspace = tmp_path / "project"
    (workspace / "real").mkdir(parents=True)
    target = workspace / "real" / "a.txt"
    target.write_text("original", encoding="utf-8")
    (workspace / "link").symlink_to("real")
    store = await _checkpoint_fixture(tmp_path, workspace)
    service = NativeCheckpointService(store, lambda _: workspace)
    checkpoint = await service.capture(
        "session", label="Before", paths=["link/a.txt", "real/a.txt"]
    )
    assert [
        (item.path, item.status) for item in await service.preview(checkpoint.id)
    ] == [("real/a.txt", "unchanged")]
    target.unlink()
    await service.restore(checkpoint.id)
    assert target.read_text(encoding="utf-8") == "original"
    assert (workspace / "link").is_symlink()
