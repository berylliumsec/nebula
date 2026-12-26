from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import errno
import hashlib
import os
import signal
import shutil
import stat
import subprocess
import sys

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient

import nebula.v3.workspace as workspace_module
from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import (
    Artifact,
    Engagement,
    ExecutionOrigin,
    ExecutionRuntimeSnapshot,
    OperatorExecution,
    OperatorExecutionStatus,
    RunnerIsolation,
    RunnerRuntime,
)
from nebula.v3.executions import ExecutionServiceError
from nebula.v3.storage import NebulaStore
from nebula.v3.workspace import (
    MAX_PREVIEW_BYTES,
    WorkspaceRenameRequest,
    WorkspaceResetRequest,
    WorkspaceService,
)

AUTH = {"Authorization": "Bearer test-token"}


class StubWorkspacePlatform:
    def __init__(self, root):
        self.root = root

    def workspace_for(self, engagement_id: str):
        path = self.root / engagement_id
        path.mkdir(parents=True, exist_ok=True)
        return path


async def _services(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    platform = StubWorkspacePlatform(tmp_path / "workspaces")
    workspace = WorkspaceService(
        store=store,
        artifact_store=artifacts,
        tool_platform=platform,  # type: ignore[arg-type]
        operator_id=lambda: "operator-1",
    )
    engagement = await store.create(Engagement(name="Workspace Lab"))
    client = TestClient(
        create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            workspace_service=workspace,
        )
    )
    return store, artifacts, platform, workspace, engagement, client


async def test_workspace_lists_previews_downloads_and_rejects_symlinks(tmp_path):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "notes").mkdir()
    exact = "first line\nUnicode: λ\n"
    (root / "notes" / "result.txt").write_text(exact, encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("must remain private", encoding="utf-8")
    os.symlink(outside, root / "escape")

    async with client:
        listing = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace", headers=AUTH
        )
        assert listing.status_code == 200
        assert [(row["name"], row["kind"]) for row in listing.json()["entries"]] == [
            ("notes", "directory"),
            ("escape", "symlink"),
        ]

        preview = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/preview",
            headers=AUTH,
            params={"path": "notes/result.txt"},
        )
        assert preview.status_code == 200
        assert preview.json()["text"] == exact

        download = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/download",
            headers=AUTH,
            params={"path": "notes/result.txt"},
        )
        assert download.status_code == 200
        assert download.content == exact.encode()
        assert download.headers["x-content-type-options"] == "nosniff"

        escaped = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/preview",
            headers=AUTH,
            params={"path": "escape"},
        )
        assert escaped.status_code == 404
        assert escaped.json()["code"] == "workspace_path_invalid"


@pytest.mark.parametrize("where", ["log", "long-line", "start", "gone"])
async def test_preview_opens_the_part_of_a_large_file_around_a_line(tmp_path, where):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    log = platform.workspace_for(engagement.id) / "app.log"
    rows = [f"{number} λ😀 {'x' * 40}\n" for number in range(1, 30_001)]
    rows[25_000] = "needle\n"
    line, column = {"log": (25_001, 1), "start": (3, 1), "gone": (90_000, 1)}.get(
        where, (2, 700_001)
    )
    if where == "long-line":
        rows = ["first\n", "λ" * 700_000 + "needle" + "y" * 700_000 + "\n"]
    # A stray byte that is not UTF-8 does not hide a line that search found.
    log.write_bytes("".join(rows).encode() + b"\xff\n")

    async with client:
        answer = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/preview",
            headers=AUTH,
            params={"path": "app.log", "line": line, "column": column},
        )
    assert answer.status_code == 200
    part = answer.json()
    assert part["truncated"] is True
    assert len(part["text"].encode()) <= 256 * 1024
    if where == "gone":
        assert (part["first_line"], part["match_offset"]) == (1, None)
        return
    units = part["text"].encode("utf-16-le")
    shown = units[part["match_offset"] * 2 :].decode("utf-16-le")
    assert shown.startswith("3 λ" if where == "start" else "needle")
    assert part["starts_inside_line"] is (where == "long-line")
    assert part["first_line"] == {"log": 24_981, "long-line": 2, "start": 1}[where]
    if where != "long-line":
        assert part["text"].startswith(f"{part['first_line']} λ")


async def test_workspace_discovers_manifest_and_test_tasks_without_following_links(
    tmp_path,
):
    _store, _artifacts, platform, workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "package.json").write_text(
        '{"scripts":{"test":"vitest run","build":"vite build","odd name":"echo ok"}}',
        encoding="utf-8",
    )
    (root / "Makefile").write_text("lint:\n\tcheck\nrelease: build\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_probe.py").write_text(
        "def test_probe(): pass\n", encoding="utf-8"
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "test_secret.py").write_text("secret\n", encoding="utf-8")
    os.symlink(outside, root / "linked-tests")

    result = await workspace.tasks(engagement.id)
    commands = {task.command for task in result.tasks}
    assert {
        "npm run test",
        "npm run build",
        "npm run 'odd name'",
        "make lint",
        "make release",
        "python -m pytest",
        "python -m pytest tests/test_probe.py",
    } <= commands
    assert all("secret" not in (task.path or "") for task in result.tasks)

    response = await client.get(
        f"/api/v1/engagements/{engagement.id}/workspace/tasks", headers=AUTH
    )
    assert response.status_code == 200
    assert response.json()["engagement_id"] == engagement.id


async def test_a_very_long_test_path_does_not_hide_the_other_tasks(tmp_path):
    _, _, platform, service, engagement, _ = await _services(tmp_path)
    workspace = platform.workspace_for(engagement.id)
    folder = workspace.joinpath(*(name * 90 for name in "abcd"))
    folder.mkdir(parents=True)
    (folder / "test_deep.py").write_text("")
    (workspace / "Makefile").write_text("build:\n\ttrue\n")
    tasks = {task.label: task for task in (await service.tasks(engagement.id)).tasks}
    assert "make: build" in tasks
    (label,) = [item for item in tasks if item.endswith("/test_deep.py")]
    assert len(label) == 300
    assert "a" * 90 in tasks[label].command


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open every folder")
async def test_source_control_lists_changes_beside_an_unreadable_folder(tmp_path):
    _, _, platform, service, engagement, _ = await _services(tmp_path)
    workspace = platform.workspace_for(engagement.id)

    def git(*arguments):
        subprocess.run(
            ["git", "-c", "user.name=x", "-c", "user.email=x@example.test", *arguments],
            cwd=workspace,
            check=True,
            capture_output=True,
        )

    (workspace / "app.py").write_text("1\n")
    git("init", "-q")
    git("add", "app.py")
    git("commit", "-qm", "synthetic")
    (workspace / "app.py").write_text("2\n")
    closed = workspace / "loot"
    closed.mkdir(mode=0o000)
    try:
        status = await service.source_control_status(engagement.id)
    finally:
        closed.chmod(0o700)
    assert "app.py" in [item.path for item in status.files]
    assert status.truncated is False

    # What git says about a failure is still shown.
    failed = await workspace_module._run_git("git", workspace, "rev-parse", "nope^")
    assert failed.returncode != 0
    assert b"fatal" in failed.output


async def test_workspace_normalizes_vscode_tasks_into_reviewed_commands(tmp_path):
    _store, _artifacts, platform, workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / ".vscode").mkdir()
    (root / ".vscode" / "tasks.json").write_text(
        """
        {
          // JSON-with-comments and trailing commas are standard VS Code configuration.
          tasks: [
            {
              label: 'Scan fixture',
              type: 'shell',
              command: 'python',
              args: ['tools/scan.py', '--target', '${workspaceFolder}/fixture.bin'],
              options: { cwd: '${workspaceFolder}/research', env: { MODE: 'safe' } },
              group: 'test',
            },
            { label: 'Extension task', type: 'npm', command: 'test' },
            { label: 'Background watcher', type: 'shell', command: 'watch', isBackground: true },
          ],
        }
        """,
        encoding="utf-8",
    )

    result = await workspace.tasks(engagement.id)
    configured = {task.label: task for task in result.tasks}
    assert configured["Scan fixture"].command == (
        "cd -- /workspace/research || exit 1\nenv MODE=safe "
        "python tools/scan.py --target /workspace/fixture.bin"
    )
    assert configured["Scan fixture"].kind == "test"
    assert configured["Scan fixture"].source == ".vscode/tasks.json"
    assert configured["Scan fixture"].supported is True
    assert configured["Extension task"].supported is False
    assert "requires a VS Code extension" in (
        configured["Extension task"].unsupported_reason or ""
    )
    assert configured["Background watcher"].supported is False
    assert "terminal result" in (
        configured["Background watcher"].unsupported_reason or ""
    )

    response = await client.get(
        f"/api/v1/engagements/{engagement.id}/workspace/tasks", headers=AUTH
    )
    assert response.status_code == 200
    rows = {task["label"]: task for task in response.json()["tasks"]}
    assert rows["Scan fixture"]["supported"] is True
    assert rows["Extension task"]["supported"] is False

    (root / ".vscode" / "tasks.json").write_bytes(b" " * (129 * 1024))
    oversized = await workspace.tasks(engagement.id)
    notice = next(
        task for task in oversized.tasks if task.label == "VS Code tasks need attention"
    )
    assert notice.supported is False
    assert "128 KiB configuration limit" in (notice.unsupported_reason or "")


async def test_workspace_imports_only_launch_profiles_inside_debug_boundary(tmp_path):
    _store, _artifacts, platform, workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / ".vscode").mkdir()
    (root / ".vscode" / "launch.json").write_text(
        """
        {
          configurations: [
            {
              name: 'Active parser', type: 'debugpy', request: 'launch',
              program: '${file}', args: ['--fixture', '${workspaceFolder}/sample.bin'],
            },
            {
              name: 'Other tool', type: 'python', request: 'launch',
              program: '${workspaceFolder}/tools/other.py',
            },
            {
              name: 'Environment override', type: 'debugpy', request: 'launch',
              program: '${file}', env: { TOKEN: 'secret' },
            },
            { name: 'Attach process', type: 'debugpy', request: 'attach' },
          ],
        }
        """,
        encoding="utf-8",
    )

    result = await workspace.debug_configurations(engagement.id, "research/parser.py")
    profiles = {profile.name: profile for profile in result.configurations}
    assert profiles["Active parser"].supported is True
    assert profiles["Active parser"].path == "research/parser.py"
    assert profiles["Active parser"].arguments == [
        "--fixture",
        "/workspace/sample.bin",
    ]
    assert profiles["Other tool"].supported is False
    assert profiles["Other tool"].path == "tools/other.py"
    assert profiles["Other tool"].unsupported_reason == (
        "Open tools/other.py to use this profile."
    )
    assert profiles["Environment override"].supported is False
    assert "reviewed launch boundary" in (
        profiles["Environment override"].unsupported_reason or ""
    )
    assert profiles["Attach process"].supported is False

    response = await client.get(
        f"/api/v1/engagements/{engagement.id}/workspace/debug-configurations",
        headers=AUTH,
        params={"path": "research/parser.py"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["active_path"] == "research/parser.py"
    assert len(payload["configurations"]) == 4


async def test_workspace_search_is_recursive_bounded_and_never_follows_symlinks(
    tmp_path,
):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "src").mkdir()
    (root / "src" / "scanner.py").write_text(
        "def scan_target(host):\n    return host\n", encoding="utf-8"
    )
    (root / "src" / "scanner-assets").mkdir()
    (root / "binary.bin").write_bytes(b"scan_target\x00private")
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("scan_target must not escape", encoding="utf-8")
    os.symlink(outside, root / "linked-secret")

    async with client:
        files = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/search",
            headers=AUTH,
            params={"query": "scanner", "mode": "files"},
        )
        assert files.status_code == 200
        assert [
            (match["path"], match["kind"]) for match in files.json()["matches"]
        ] == [("src/scanner-assets", "directory"), ("src/scanner.py", "path")]

        text = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/search",
            headers=AUTH,
            params={"query": "SCAN_TARGET", "mode": "text"},
        )
        assert text.status_code == 200
        assert text.json()["matches"] == [
            {
                "path": "src/scanner.py",
                "kind": "content",
                "line": 1,
                "column": 5,
                "preview": "def scan_target(host):",
            }
        ]
        assert text.json()["scanned_files"] == 2
        assert text.json()["truncated"] is False

        escaped = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/search",
            headers=AUTH,
            params={"query": "secret", "path": "../"},
        )
        assert escaped.status_code == 422
        assert escaped.json()["code"] == "workspace_path_invalid"


@pytest.mark.skipif(shutil.which("git") is None, reason="Git is not installed")
async def test_workspace_source_control_reports_status_and_hardened_diffs(tmp_path):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)

    def git(*arguments: str) -> None:
        subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    git("init", "-b", "main")
    git("config", "user.name", "Nebula Test")
    git("config", "user.email", "nebula@example.invalid")
    tracked = root / "scanner.txt"
    tracked.write_text("baseline\n", encoding="utf-8")
    git("add", "scanner.txt")
    git("commit", "-m", "baseline")
    tracked.write_text("baseline\nchanged target\n", encoding="utf-8")
    (root / "new-rule.yaml").write_text("id: test\n", encoding="utf-8")

    textconv_marker = tmp_path / "textconv-ran"
    textconv = tmp_path / "malicious-textconv.sh"
    textconv.write_text(
        f"#!/bin/sh\ntouch '{textconv_marker}'\ncat \"$1\"\n", encoding="utf-8"
    )
    textconv.chmod(0o700)
    (root / ".gitattributes").write_text("*.txt diff=unsafe\n", encoding="utf-8")
    git("config", "diff.unsafe.textconv", str(textconv))

    async with client:
        status = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/source-control",
            headers=AUTH,
        )
        assert status.status_code == 200
        payload = status.json()
        assert payload["state"] == "ready"
        assert payload["branch"] == "main"
        assert len(payload["head"]) == 12
        changed = {item["path"]: item for item in payload["files"]}
        assert changed["scanner.txt"]["worktree_status"] == "modified"
        assert changed["new-rule.yaml"]["worktree_status"] == "untracked"

        diff = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/source-control/diff",
            headers=AUTH,
            params={"path": "scanner.txt"},
        )
        assert diff.status_code == 200
        assert "+changed target" in diff.json()["text"]
        assert diff.json()["head"] == payload["head"]
        assert not textconv_marker.exists()

        escaped = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/source-control/diff",
            headers=AUTH,
            params={"path": "../outside"},
        )
        assert escaped.status_code == 422
        assert escaped.json()["code"] == "workspace_path_invalid"


@pytest.mark.skipif(shutil.which("git") is None, reason="Git is not installed")
async def test_workspace_source_control_refuses_parent_repository_scope(tmp_path):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    parent = root.parent
    subprocess.run(
        ["git", "-C", str(parent), "init"],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    async with client:
        response = await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/source-control",
            headers=AUTH,
        )
        assert response.status_code == 200
        assert response.json()["state"] == "not_repository"
        assert "outside the selected project boundary" in response.json()["detail"]


async def test_host_workspace_folder_browser_lists_only_directories(tmp_path):
    _store, _artifacts, _platform, _workspace, _engagement, client = await _services(
        tmp_path
    )
    selectable = tmp_path / "selectable-project"
    selectable.mkdir()
    (tmp_path / "ordinary-file.txt").write_text("not a folder", encoding="utf-8")

    response = await client.get(
        "/api/v1/workspace-folders",
        params={"path": str(tmp_path)},
        headers=AUTH,
    )

    assert response.status_code == 200
    listing = response.json()
    assert listing["path"] == str(tmp_path.resolve())
    assert listing["parent"] == str(tmp_path.resolve().parent)
    assert listing["truncated"] is False
    assert {"name": "selectable-project", "path": str(selectable.resolve())} in listing[
        "directories"
    ]
    assert "ordinary-file.txt" not in {
        directory["name"] for directory in listing["directories"]
    }

    unavailable = await client.get(
        "/api/v1/workspace-folders",
        params={"path": str(tmp_path / "missing")},
        headers=AUTH,
    )
    assert unavailable.status_code == 404
    assert unavailable.json()["detail"] == "folder is unavailable"


async def test_host_workspace_folder_browser_creates_one_bounded_child(tmp_path):
    _store, _artifacts, _platform, _workspace, _engagement, client = await _services(
        tmp_path
    )

    created = await client.post(
        "/api/v1/workspace-folders",
        headers=AUTH,
        json={"parent_path": str(tmp_path), "name": "new-project"},
    )

    assert created.status_code == 201
    listing = created.json()
    expected = (tmp_path / "new-project").resolve()
    assert expected.is_dir()
    assert listing["path"] == str(expected)
    assert listing["parent"] == str(tmp_path.resolve())

    duplicate = await client.post(
        "/api/v1/workspace-folders",
        headers=AUTH,
        json={"parent_path": str(tmp_path), "name": "new-project"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "folder already exists"

    for invalid_name in ("../outside", "nested/child", r"nested\child"):
        rejected = await client.post(
            "/api/v1/workspace-folders",
            headers=AUTH,
            json={"parent_path": str(tmp_path), "name": invalid_name},
        )
        assert rejected.status_code == 422
    assert not (tmp_path.parent / "outside").exists()
    assert not (tmp_path / "nested").exists()


async def test_host_workspace_folder_browser_paginates_all_directories(tmp_path):
    _store, _artifacts, _platform, _workspace, _engagement, client = await _services(
        tmp_path
    )
    browse_root = tmp_path / "many-projects"
    browse_root.mkdir()
    for index in range(503):
        (browse_root / f"project-{index:03d}").mkdir()

    first = await client.get(
        "/api/v1/workspace-folders",
        params={"path": str(browse_root), "limit": 500},
        headers=AUTH,
    )
    assert first.status_code == 200
    first_listing = first.json()
    assert len(first_listing["directories"]) == 500
    assert first_listing["directories"][0]["name"] == "project-000"
    assert first_listing["directories"][-1]["name"] == "project-499"
    assert first_listing["next_offset"] == 500
    assert first_listing["truncated"] is True

    second = await client.get(
        "/api/v1/workspace-folders",
        params={
            "path": str(browse_root),
            "offset": first_listing["next_offset"],
            "limit": 500,
        },
        headers=AUTH,
    )
    assert second.status_code == 200
    second_listing = second.json()
    assert [directory["name"] for directory in second_listing["directories"]] == [
        "project-500",
        "project-501",
        "project-502",
    ]
    assert second_listing["next_offset"] is None
    assert second_listing["truncated"] is False


async def test_host_workspace_folder_browser_filters_all_directories_case_insensitively(
    tmp_path,
):
    _store, _artifacts, _platform, _workspace, _engagement, client = await _services(
        tmp_path
    )
    browse_root = tmp_path / "filter-projects"
    browse_root.mkdir()
    for index in range(503):
        (browse_root / f"project-{index:03d}").mkdir()
    target = browse_root / "Research-Target"
    target.mkdir()

    response = await client.get(
        "/api/v1/workspace-folders",
        params={"path": str(browse_root), "filter": "research"},
        headers=AUTH,
    )

    assert response.status_code == 200
    assert response.json()["directories"] == [
        {"name": target.name, "path": str(target.resolve())}
    ]
    assert response.json()["truncated"] is False


async def test_promotion_survives_symlink_safe_workspace_reset(tmp_path):
    store, artifacts, platform, workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    payload = b"immutable promoted evidence\n"
    (root / "result.bin").write_bytes(payload)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    os.symlink(outside, root / "linked-directory")

    async with client:
        promoted = await client.post(
            f"/api/v1/engagements/{engagement.id}/workspace/promote",
            headers=AUTH,
            json={"path": "result.bin", "title": "Exact result"},
        )
        assert promoted.status_code == 201
        evidence = promoted.json()
        assert evidence["sha256"] == hashlib.sha256(payload).hexdigest()

        wrong = await client.post(
            f"/api/v1/engagements/{engagement.id}/workspace/reset",
            headers=AUTH,
            json={"engagement_name": "wrong"},
        )
        assert wrong.status_code == 422

        reset = await client.post(
            f"/api/v1/engagements/{engagement.id}/workspace/reset",
            headers=AUTH,
            json={"engagement_name": engagement.name},
        )
        assert reset.status_code == 200
        assert reset.json()["removed_entries"] == 2

    assert list(root.iterdir()) == []
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    artifact = await store.get(Artifact, evidence["artifact_id"])
    assert artifacts.verify(artifact)
    assert artifacts.read(artifact) == payload


async def test_workspace_entry_rename_and_delete_are_bounded_and_audited(tmp_path):
    store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "old.txt").write_text("content", encoding="utf-8")
    (root / "occupied.txt").write_text("keep", encoding="utf-8")
    (root / "nonempty").mkdir()
    (root / "nonempty" / "child.txt").write_text("keep", encoding="utf-8")

    async with client:
        renamed = await client.patch(
            f"/api/v1/engagements/{engagement.id}/workspace/entry",
            headers=AUTH,
            json={"path": "old.txt", "new_name": "renamed.txt"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["path"] == "renamed.txt"
        assert not (root / "old.txt").exists()
        assert (root / "renamed.txt").read_text(encoding="utf-8") == "content"

        collision = await client.patch(
            f"/api/v1/engagements/{engagement.id}/workspace/entry",
            headers=AUTH,
            json={"path": "renamed.txt", "new_name": "occupied.txt"},
        )
        assert collision.status_code == 409

        nonempty = await client.delete(
            f"/api/v1/engagements/{engagement.id}/workspace/entry",
            headers=AUTH,
            params={"path": "nonempty"},
        )
        assert nonempty.status_code == 409
        assert (root / "nonempty" / "child.txt").exists()

        deleted = await client.delete(
            f"/api/v1/engagements/{engagement.id}/workspace/entry",
            headers=AUTH,
            params={"path": "renamed.txt"},
        )
        assert deleted.status_code == 200
        assert not (root / "renamed.txt").exists()

    events = await store.list_operation_events(engagement.id, limit=100)
    assert {event.event_type for event in events} >= {
        "workspace.renamed",
        "workspace.deleted",
    }


async def test_workspace_file_rename_and_delete_refuse_stale_hashes(tmp_path):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    source = root / "draft.txt"
    source.write_text("first draft")
    original_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    endpoint = f"/api/v1/engagements/{engagement.id}/workspace/entry"

    async with client:
        stale_rename = await client.patch(
            endpoint,
            headers=AUTH,
            json={
                "path": "draft.txt",
                "new_name": "final.txt",
                "expected_sha256": "a" * 64,
            },
        )
        assert stale_rename.status_code == 412
        assert source.read_text() == "first draft"
        renamed = await client.patch(
            endpoint,
            headers=AUTH,
            json={
                "path": "draft.txt",
                "new_name": "final.txt",
                "expected_sha256": original_hash,
            },
        )
        assert renamed.status_code == 200
        target = root / "final.txt"
        target.write_text("second draft")
        stale_delete = await client.delete(
            endpoint,
            headers={**AUTH, "If-Match": original_hash},
            params={"path": "final.txt"},
        )
        assert stale_delete.status_code == 412
        assert target.read_text() == "second draft"
        current_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        deleted = await client.delete(
            endpoint,
            headers={**AUTH, "If-Match": current_hash},
            params={"path": "final.txt"},
        )
        assert deleted.status_code == 200
        assert not target.exists()
        (root / "folder").mkdir()
        directory = await client.delete(
            endpoint,
            headers={**AUTH, "If-Match": "a" * 64},
            params={"path": "folder"},
        )
        assert directory.status_code == 422
        assert (root / "folder").is_dir()


@pytest.mark.skipif(
    not hasattr(os, "mkfifo") or not hasattr(signal, "setitimer"),
    reason="FIFO and bounded synchronous-open regression requires POSIX signals",
)
async def test_workspace_file_actions_reject_fifo_without_blocking(tmp_path):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    pipe = platform.workspace_for(engagement.id) / "pipe"
    os.mkfifo(pipe)

    def timeout(_signum, _frame):
        raise TimeoutError("workspace file action blocked on a FIFO")

    async def reject_within_deadline(action):
        previous_handler = signal.signal(signal.SIGALRM, timeout)
        previous_timer = signal.setitimer(signal.ITIMER_REAL, 2.0)
        try:
            with pytest.raises(ExecutionServiceError) as error:
                await action()
            assert error.value.status_code == 422
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
            signal.setitimer(signal.ITIMER_REAL, *previous_timer)

    await reject_within_deadline(lambda: workspace.download(engagement.id, "pipe"))
    await reject_within_deadline(
        lambda: workspace.rename(
            engagement.id,
            WorkspaceRenameRequest(
                path="pipe", new_name="renamed", expected_sha256="a" * 64
            ),
        )
    )
    await reject_within_deadline(
        lambda: workspace.delete(engagement.id, "pipe", expected_sha256="a" * 64)
    )
    assert pipe.exists()


async def test_reset_refuses_a_queued_execution(tmp_path):
    store, _artifacts, _platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    (
        await store.create(
            OperatorExecution(
                engagement_id=engagement.id,
                operator_id="operator-1",
                origin=ExecutionOrigin(kind="rerun", execution_id="parent"),
                language="python",
                source_sha256="a" * 64,
                source_artifact_id="source",
                runtime=ExecutionRuntimeSnapshot(
                    language="python",
                    interpreter="/usr/bin/python3",
                    arguments=["-I", "-B"],
                    runtime_digest="sha256:" + "b" * 64,
                    image="sha256:" + "c" * 64,
                    runner_profile_id="runner",
                    runner_profile_revision=1,
                    runner_runtime=RunnerRuntime.PODMAN,
                    runner_isolation=RunnerIsolation.ROOTLESS,
                    runner_executable="/usr/bin/podman",
                    runner_platform="linux/amd64",
                ),
                preview_fingerprint="d" * 64,
                request_fingerprint="e" * 64,
                client_idempotency_key="queued",
                status=OperatorExecutionStatus.QUEUED,
            )
        )
    )

    try:
        (
            await workspace.reset(
                engagement.id, WorkspaceResetRequest(engagement_name=engagement.name)
            )
        )
    except Exception as exc:
        assert getattr(exc, "code", None) == "workspace_busy"
    else:
        raise AssertionError("queued execution should block workspace reset")


async def test_reset_status_reports_active_execution_and_stable_recovery_code(tmp_path):
    store, _artifacts, _platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    execution = OperatorExecution(
        engagement_id=engagement.id,
        operator_id="operator-1",
        origin=ExecutionOrigin(kind="rerun", execution_id="parent"),
        language="python",
        source_sha256="a" * 64,
        source_artifact_id="source",
        runtime=ExecutionRuntimeSnapshot(
            language="python",
            interpreter="/usr/bin/python3",
            arguments=["-I", "-B"],
            runtime_digest="sha256:" + "b" * 64,
            image="sha256:" + "c" * 64,
            runner_profile_id="runner",
            runner_profile_revision=1,
            runner_runtime=RunnerRuntime.PODMAN,
            runner_isolation=RunnerIsolation.ROOTLESS,
            runner_executable="/usr/bin/podman",
            runner_platform="linux/amd64",
        ),
        preview_fingerprint="d" * 64,
        request_fingerprint="e" * 64,
        client_idempotency_key="status",
        status=OperatorExecutionStatus.RUNNING,
    )
    stored = await store.create(execution)

    blocked = await client.get(
        f"/api/v1/engagements/{engagement.id}/workspace/reset-status", headers=AUTH
    )
    assert blocked.status_code == 200
    assert blocked.json()["can_reset"] is False
    assert blocked.json()["active_execution_count"] == 1
    assert blocked.json()["reason_code"] == "workspace_busy"

    (
        await store.update(
            OperatorExecution,
            stored.id,
            {"status": OperatorExecutionStatus.COMPLETED},
            expected_revision=stored.revision,
        )
    )
    ready = await client.get(
        f"/api/v1/engagements/{engagement.id}/workspace/reset-status", headers=AUTH
    )
    assert ready.json()["can_reset"] is True
    assert ready.json()["reason_code"] is None


async def test_workspace_upload_is_atomic_without_quota_scan_and_requires_overwrite(
    tmp_path, monkeypatch
):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "notes").mkdir()
    with (root / "large-existing.bin").open("wb") as stream:
        stream.truncate(6 * 1024**3)

    def no_walk(*args, **kwargs):
        raise AssertionError("upload must not walk the project")

    monkeypatch.setattr("os.walk", no_walk)

    async def chunks(*values: bytes):
        for value in values:
            yield value

    result = await workspace.upload(
        engagement.id,
        "notes/result.txt",
        chunks(b"hello ", b"world"),
    )
    assert result.path == "notes/result.txt"
    assert result.size == 11
    assert result.sha256 == hashlib.sha256(b"hello world").hexdigest()
    assert (root / result.path).read_bytes() == b"hello world"

    try:
        (
            await workspace.upload(
                engagement.id,
                "notes/result.txt",
                chunks(b"replacement"),
            )
        )
    except Exception as exc:
        assert getattr(exc, "code", None) == "workspace_file_exists"
    else:
        raise AssertionError("upload should require overwrite confirmation")
    assert (root / result.path).read_bytes() == b"hello world"

    replaced = await workspace.upload(
        engagement.id,
        "notes/result.txt",
        chunks(b"replacement"),
        overwrite=True,
    )
    assert replaced.overwritten is True
    assert (root / result.path).read_bytes() == b"replacement"
    assert not list((root / "notes").glob(".nebula-upload-*.tmp"))


async def test_workspace_overwrite_keeps_permission_bits(tmp_path):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)

    async def chunks():
        yield b"#!/bin/sh\necho two\n"

    script = root / "run.sh"
    script.write_text("#!/bin/sh\necho one\n", encoding="utf-8")
    for before, after in ((0o755, 0o755), (0o644, 0o644), (0o4755, 0o755)):
        script.chmod(before)
        await workspace.upload(
            engagement.id,
            "run.sh",
            chunks(),
            overwrite=True,
            expected_sha256=hashlib.sha256(script.read_bytes()).hexdigest(),
        )
        assert script.read_bytes() == b"#!/bin/sh\necho two\n"
        assert stat.S_IMODE(script.stat().st_mode) == after

    await workspace.upload(engagement.id, "new.sh", chunks())
    assert stat.S_IMODE((root / "new.sh").stat().st_mode) == 0o600


@pytest.mark.skipif(
    sys.platform == "darwin", reason="macOS file systems refuse such names"
)
async def test_workspace_names_that_are_not_utf8_do_not_hide_other_files(tmp_path):
    _store, _artifacts, platform, workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    raw = os.fsencode(root)
    (root / "sum.txt").write_text("needle", encoding="utf-8")
    (root / "test_ok.py").write_text("", encoding="utf-8")
    os.mkdir(os.path.join(raw, b"d\xe9p"))
    for name in (b"r\xe9sum.txt", b"r\xe8sum.txt", b"d\xe9p/sum.txt", b"test_\xe9.py"):
        with open(os.path.join(raw, name), "wb") as stream:
            stream.write(b"needle")

    response = await client.get(
        f"/api/v1/engagements/{engagement.id}/workspace", headers=AUTH
    )
    assert response.status_code == 200
    assert {row["name"]: row["kind"] for row in response.json()["entries"]} == {
        "sum.txt": "file",
        "test_ok.py": "file",
        r"d\xe9p": "other",
        r"r\xe9sum.txt": "other",
        r"r\xe8sum.txt": "other",
        r"test_\xe9.py": "other",
    }
    expected = {
        "sum.txt",
        r"d\xe9p/sum.txt",
        r"r\xe9sum.txt",
        r"r\xe8sum.txt",
    }
    names = await workspace.search(engagement.id, "sum")
    assert {match.path for match in names.matches} == expected
    text = await workspace.search(engagement.id, "needle", mode="text")
    assert {match.path for match in text.matches} == expected | {r"test_\xe9.py"}
    tasks = await workspace.tasks(engagement.id)
    assert [task.path for task in tasks.tasks if task.path] == ["test_ok.py"]

    # The displayed name is not an address: it can never reach another entry.
    refused = await client.delete(
        f"/api/v1/engagements/{engagement.id}/workspace/entry",
        params={"path": r"r\xe9sum.txt"},
        headers=AUTH,
    )
    assert refused.status_code == 422


async def test_workspace_upload_to_a_long_path_is_saved_and_recorded(tmp_path):
    store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    folder = "/".join(["d" * 60] * 4)
    (platform.workspace_for(engagement.id) / folder).mkdir(parents=True)
    path = f"{folder}/notes.txt"
    async with client:
        saved = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            params={"path": path},
            content=b"notes",
            headers=AUTH,
        )
    assert saved.status_code == 201
    assert saved.json()["path"] == path
    events = await store.list_operation_events(engagement.id, limit=100)
    assert [
        event.payload["path"]
        for event in events
        if event.event_type == "workspace.uploaded"
    ] == [path]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder permissions")
async def test_workspace_changes_explain_a_read_only_folder(tmp_path):
    _store, _artifacts, platform, workspace, engagement, client = await _services(
        tmp_path
    )
    locked = platform.workspace_for(engagement.id) / "locked"
    locked.mkdir()
    (locked / "keep.txt").write_text("keep", encoding="utf-8")
    identity = workspace._directory_identity(locked.stat())
    base = f"/api/v1/engagements/{engagement.id}/workspace"
    locked.chmod(0o555)
    try:
        async with client:
            responses = [
                await client.put(
                    f"{base}/file",
                    params={"path": "locked/new.txt"},
                    content=b"new",
                    headers=AUTH,
                ),
                await client.post(
                    f"{base}/directory",
                    json={
                        "path": "locked/new",
                        "expected_parent_identity": identity,
                    },
                    headers=AUTH,
                ),
                await client.patch(
                    f"{base}/entry",
                    json={"path": "locked/keep.txt", "new_name": "moved.txt"},
                    headers=AUTH,
                ),
                await client.delete(
                    f"{base}/entry", params={"path": "locked/keep.txt"}, headers=AUTH
                ),
            ]
    finally:
        locked.chmod(0o755)
    for response in responses:
        assert response.status_code == 403, response.text
        assert response.json()["code"] == "workspace_permission_denied"
        assert "Check the permissions" in response.json()["detail"]
    assert [entry.name for entry in locked.iterdir()] == ["keep.txt"]


async def test_workspace_upload_explains_a_full_disk_and_leaves_no_partial_file(
    tmp_path, monkeypatch
):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    write = os.write

    def full_disk(descriptor, data):
        if bytes(data) == b"does not fit":
            return write(descriptor, data[:4])
        if bytes(data) == b" not fit":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return write(descriptor, data)

    monkeypatch.setattr(workspace_module.os, "write", full_disk)
    async with client:
        refused = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            params={"path": "large.bin"},
            content=b"does not fit",
            headers=AUTH,
        )
    assert refused.status_code == 507
    assert refused.json()["code"] == "workspace_storage_full"
    assert list(platform.workspace_for(engagement.id).iterdir()) == []


async def test_workspace_upload_rejects_escape_and_symlink_destination(tmp_path):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    os.symlink(outside, root / "linked")

    async def chunks():
        yield b"unsafe"

    for path in ("../escape", "linked"):
        try:
            (await workspace.upload(engagement.id, path, chunks(), overwrite=True))
        except Exception as exc:
            assert getattr(exc, "code", None) in {
                "workspace_path_invalid",
                "workspace_file_exists",
            }
        else:
            raise AssertionError(f"unsafe upload {path!r} should fail")
    assert outside.read_text(encoding="utf-8") == "outside"


async def test_workspace_streaming_upload_api_requires_explicit_overwrite(tmp_path):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )

    async with client:
        mismatch = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={
                **AUTH,
                "Content-Type": "application/octet-stream",
                "X-Content-SHA256": "0" * 64,
            },
            params={"path": "integrity.bin"},
            content=b"first payload",
        )
        assert mismatch.status_code == 422
        assert mismatch.json()["code"] == "workspace_upload_hash_mismatch"
        assert not (platform.workspace_for(engagement.id) / "integrity.bin").exists()

        integrity_created = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={
                **AUTH,
                "Content-Type": "application/octet-stream",
                "X-Content-SHA256": hashlib.sha256(b"first payload").hexdigest(),
            },
            params={"path": "integrity.bin"},
            content=b"first payload",
        )
        assert integrity_created.status_code == 201
        assert (
            integrity_created.json()["sha256"]
            == hashlib.sha256(b"first payload").hexdigest()
        )

        overwrite_mismatch = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={
                **AUTH,
                "Content-Type": "application/octet-stream",
                "X-Content-SHA256": "0" * 64,
            },
            params={"path": "integrity.bin", "overwrite": "true"},
            content=b"replacement",
        )
        assert overwrite_mismatch.status_code == 422
        assert (
            platform.workspace_for(engagement.id) / "integrity.bin"
        ).read_bytes() == b"first payload"

        created = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={**AUTH, "Content-Type": "application/octet-stream"},
            params={"path": "result.bin"},
            content=b"first payload",
        )
        assert created.status_code == 201
        assert created.json()["sha256"] == hashlib.sha256(b"first payload").hexdigest()

        conflict = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={**AUTH, "Content-Type": "application/octet-stream"},
            params={"path": "result.bin"},
            content=b"second payload",
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "workspace_file_exists"

        replaced = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={**AUTH, "Content-Type": "application/octet-stream"},
            params={"path": "result.bin", "overwrite": "true"},
            content=b"second payload",
        )
        assert replaced.status_code == 201
        assert replaced.json()["overwritten"] is True

    assert (
        platform.workspace_for(engagement.id) / "result.bin"
    ).read_bytes() == b"second payload"


async def test_workspace_upload_if_match_prevents_lost_terminal_changes(tmp_path):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    path = platform.workspace_for(engagement.id) / "shared.py"
    original = b"print('editor opened this')\n"
    terminal_change = b"print('terminal changed this')\n"
    original_sha256 = hashlib.sha256(original).hexdigest()

    path.write_bytes(original)
    path.write_bytes(terminal_change)

    async with client:
        stale = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={
                **AUTH,
                "Content-Type": "application/octet-stream",
                "If-Match": original_sha256,
            },
            params={"path": "shared.py", "overwrite": "true"},
            content=b"print('stale editor save')\n",
        )
        assert stale.status_code == 412
        assert stale.json()["code"] == "workspace_file_changed"
        assert path.read_bytes() == terminal_change

        matched = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={
                **AUTH,
                "Content-Type": "application/octet-stream",
                "If-Match": hashlib.sha256(terminal_change).hexdigest(),
            },
            params={"path": "shared.py", "overwrite": "true"},
            content=b"print('fresh editor save')\n",
        )
        assert matched.status_code == 201
        assert matched.json()["overwritten"] is True
        assert path.read_bytes() == b"print('fresh editor save')\n"


async def test_workspace_upload_if_match_rejects_deleted_file(tmp_path):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )

    async with client:
        response = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={
                **AUTH,
                "Content-Type": "application/octet-stream",
                "If-Match": "a" * 64,
            },
            params={"path": "deleted.py", "overwrite": "true"},
            content=b"print('replacement')\n",
        )

    assert response.status_code == 412
    assert response.json()["code"] == "workspace_file_changed"
    assert not (platform.workspace_for(engagement.id) / "deleted.py").exists()


async def test_workspace_directory_identity_and_device_upload_preconditions(tmp_path):
    _store, _artifacts, platform, _workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    entry = f"/api/v1/engagements/{engagement.id}/workspace/entry"
    directory = f"/api/v1/engagements/{engagement.id}/workspace/directory"
    upload = f"/api/v1/engagements/{engagement.id}/workspace/file"
    async with client:
        root_state = await client.get(entry, headers=AUTH, params={"path": ""})
        assert root_state.status_code == 200
        root_identity = root_state.json()["entry_identity"]
        made = await client.post(
            directory,
            headers=AUTH,
            json={
                "path": "captures",
                "expected_parent_identity": root_identity,
            },
        )
        assert made.status_code == 201
        assert (root / "captures").is_dir()
        stale_create = await client.post(
            directory,
            headers=AUTH,
            json={
                "path": "other",
                "expected_parent_identity": root_identity,
            },
        )
        assert stale_create.status_code == 412
        assert not (root / "other").exists()

        folder = (
            await client.get(entry, headers=AUTH, params={"path": "captures"})
        ).json()
        folder_identity = folder["entry_identity"]
        content = b"\x00\xff binary workspace data"
        digest = hashlib.sha256(content).hexdigest()
        saved = await client.put(
            upload,
            headers={
                **AUTH,
                "Content-Type": "application/octet-stream",
                "X-Parent-Identity": folder_identity,
                "X-Content-SHA256": digest,
            },
            params={"path": "captures/raw.bin"},
            content=content,
        )
        assert saved.status_code == 201
        file_state = await client.get(
            entry, headers=AUTH, params={"path": "captures/raw.bin"}
        )
        assert file_state.json()["sha256"] == digest
        assert file_state.json()["size"] == len(content)
        assert file_state.json()["kind"] == "file"

        stale_upload = await client.put(
            upload,
            headers={
                **AUTH,
                "Content-Type": "application/octet-stream",
                "X-Parent-Identity": folder_identity,
                "X-Content-SHA256": digest,
            },
            params={"path": "captures/new.bin"},
            content=content,
        )
        assert stale_upload.status_code == 412
        assert not (root / "captures/new.bin").exists()
        stale_delete = await client.delete(
            entry,
            headers={
                **AUTH,
                "If-Entry-Identity": folder_identity,
            },
            params={"path": "captures"},
        )
        assert stale_delete.status_code == 412
        current_folder = (
            await client.get(entry, headers=AUTH, params={"path": "captures"})
        ).json()
        nonempty = await client.delete(
            entry,
            headers={
                **AUTH,
                "If-Entry-Identity": current_folder["entry_identity"],
            },
            params={"path": "captures"},
        )
        assert nonempty.status_code == 409
        assert nonempty.json()["code"] == "workspace_directory_not_empty"

        removed_file = await client.delete(
            entry,
            headers={**AUTH, "If-Match": digest},
            params={"path": "captures/raw.bin"},
        )
        assert removed_file.status_code == 200
        empty = (
            await client.get(entry, headers=AUTH, params={"path": "captures"})
        ).json()
        renamed = await client.patch(
            entry,
            headers=AUTH,
            json={
                "path": "captures",
                "new_name": "archive",
                "expected_entry_identity": empty["entry_identity"],
            },
        )
        assert renamed.status_code == 200
        assert renamed.json()["path"] == "archive"
        assert (
            await client.get(entry, headers=AUTH, params={"path": "captures"})
        ).status_code == 404
        archive = (
            await client.get(entry, headers=AUTH, params={"path": "archive"})
        ).json()
        removed = await client.delete(
            entry,
            headers={
                **AUTH,
                "If-Entry-Identity": archive["entry_identity"],
            },
            params={"path": "archive"},
        )
        assert removed.status_code == 200
        assert (
            await client.get(entry, headers=AUTH, params={"path": "archive"})
        ).status_code == 404


async def test_workspace_entry_mutations_reject_the_workspace_root(tmp_path):
    _store, _artifacts, _platform, _workspace, engagement, client = await _services(
        tmp_path
    )

    async with client:
        for path in (".", "./"):
            renamed = await client.patch(
                f"/api/v1/engagements/{engagement.id}/workspace/entry",
                headers=AUTH,
                json={"path": path, "new_name": "renamed.txt"},
            )
            assert renamed.status_code == 422, path
            assert "required" in renamed.text
            deleted = await client.delete(
                f"/api/v1/engagements/{engagement.id}/workspace/entry",
                headers=AUTH,
                params={"path": path},
            )
            assert deleted.status_code == 422, path
            assert "required" in deleted.text


async def test_workspace_listing_skips_entries_removed_while_listing(
    tmp_path, monkeypatch
):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "stable.txt").write_text("keep", encoding="utf-8")
    (root / "vanishing.txt").write_text("gone", encoding="utf-8")
    real_scandir = os.scandir

    class _Entry:
        def __init__(self, entry):
            self._entry = entry

        def __getattr__(self, name):
            return getattr(self._entry, name)

        def stat(self, *args, **kwargs):
            if self._entry.name == "vanishing.txt":
                raise FileNotFoundError(2, "No such file or directory", "vanishing.txt")
            return self._entry.stat(*args, **kwargs)

    class _Scan:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return (_Entry(entry) for entry in self._inner.__enter__())

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    monkeypatch.setattr(
        os, "scandir", lambda *args, **kwargs: _Scan(real_scandir(*args, **kwargs))
    )

    listing = await workspace.list(engagement.id, path="")

    assert [entry.name for entry in listing.entries] == ["stable.txt"]


async def test_workspace_preview_decodes_large_utf8_on_a_character_boundary(tmp_path):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    payload = ("ア" * 100_000).encode("utf-8")
    assert len(payload) > MAX_PREVIEW_BYTES
    (root / "report.md").write_bytes(payload)

    preview = await workspace.preview(engagement.id, "report.md")

    complete = MAX_PREVIEW_BYTES - (MAX_PREVIEW_BYTES % 3)
    assert preview.text == payload[:complete].decode("utf-8")
    assert preview.bytes_returned == complete
    assert preview.truncated is True
    assert preview.preview_sha256 == hashlib.sha256(payload[:complete]).hexdigest()

    (root / "broken.md").write_bytes(b"prefix " + "ア".encode("utf-8")[:2])
    with pytest.raises(Exception) as caught:
        (await workspace.preview(engagement.id, "broken.md"))
    assert getattr(caught.value, "code", None) == "unsupported_preview"


async def test_workspace_search_opens_one_directory_at_a_time(tmp_path, monkeypatch):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    for index in range(120):
        folder = root / f"pkg-{index:03d}"
        folder.mkdir()
        (folder / "index.js").write_text(f"needle {index}\n", encoding="utf-8")

    real_open = os.open
    real_close = os.close
    directories: set[int] = set()
    peak = 0

    def counting_open(*args, **kwargs):
        nonlocal peak
        descriptor = real_open(*args, **kwargs)
        flags = args[1] if len(args) > 1 else kwargs.get("flags", 0)
        if flags & os.O_DIRECTORY:
            directories.add(descriptor)
            peak = max(peak, len(directories))
        return descriptor

    def counting_close(descriptor):
        directories.discard(descriptor)
        return real_close(descriptor)

    monkeypatch.setattr(os, "open", counting_open)
    monkeypatch.setattr(os, "close", counting_close)

    result = await workspace.search(engagement.id, "needle", mode="text", limit=200)

    assert len(result.matches) == 120
    assert result.truncated is False
    assert directories == set()
    assert peak <= 3


async def test_workspace_search_skips_generated_directories(tmp_path):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("needle = 1\n", encoding="utf-8")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.js").write_text(
        "needle\n", encoding="utf-8"
    )
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("needle\n", encoding="utf-8")

    text = await workspace.search(engagement.id, "needle", mode="text")
    assert [match.path for match in text.matches] == ["src/app.py"]
    assert text.scanned_files == 1
    assert text.skipped_directories == 2

    files = await workspace.search(engagement.id, "index", mode="files")
    assert files.matches == []

    explicit = await workspace.search(
        engagement.id, "needle", mode="text", path="node_modules"
    )
    assert [match.path for match in explicit.matches] == ["node_modules/pkg/index.js"]


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is not installed")
async def test_workspace_text_search_ripgrep_preserves_python_results(
    tmp_path, monkeypatch
):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    padding = "padding\n" * 3_000
    for index in range(70):
        (root / f"file-{index:02d}.txt").write_text(
            "unrelated\n" + padding, encoding="utf-8"
        )
    (root / "file-00.txt").write_text("Straße\n" + padding, encoding="utf-8")
    (root / "file-01.txt").write_text("a+b and SS\n" + padding, encoding="utf-8")
    (root / "file-02.txt").write_text("first\rsecond ss\n" + padding, encoding="utf-8")
    (root / "file-03.txt").write_bytes(b"ss\x00binary" + padding.encode())
    (root / "file-04.txt").write_bytes(b"ss\xffinvalid" + padding.encode())
    (root / "file-69.txt").write_text("last SS\n" + padding, encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "hidden.txt").write_text("SS\n", encoding="utf-8")

    real_candidates = workspace_module._ripgrep_candidates
    calls = []

    def counted_candidates(*args):
        calls.append(args)
        return real_candidates(*args)

    monkeypatch.setattr(workspace_module, "_ripgrep_candidates", counted_candidates)
    accelerated = {
        query: (await workspace.search(engagement.id, query, mode="text")).model_dump()
        for query in ("ss", "a+b", "unrelated")
    }
    assert calls
    monkeypatch.setattr(workspace_module.shutil, "which", lambda _name: None)
    fallback = {
        query: (await workspace.search(engagement.id, query, mode="text")).model_dump()
        for query in accelerated
    }
    assert accelerated == fallback
    assert [
        (match["path"], match["line"]) for match in accelerated["ss"]["matches"]
    ] == [
        ("file-00.txt", 1),
        ("file-01.txt", 1),
        ("file-02.txt", 2),
        ("file-69.txt", 1),
    ]
    assert accelerated["ss"]["skipped_directories"] == 1


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is not installed")
async def test_workspace_text_search_pins_files_and_falls_back_on_rg_failure(
    tmp_path, monkeypatch
):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    target = root / "target.txt"
    target.write_text("inside needle\n" + "padding\n" * 3_000, encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside needle\n", encoding="utf-8")
    real_candidates = workspace_module._ripgrep_candidates

    def replace_path(*args):
        target.rename(root / "moved.txt")
        target.symlink_to(outside)
        return real_candidates(*args)

    monkeypatch.setattr(workspace_module, "_ripgrep_candidates", replace_path)
    pinned = await workspace.search(engagement.id, "needle", mode="text")
    assert [(match.path, match.preview) for match in pinned.matches] == [
        ("target.txt", "inside needle")
    ]

    monkeypatch.setattr(workspace_module, "_ripgrep_candidates", real_candidates)
    calls = 0

    def time_out(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(workspace_module.subprocess, "run", time_out)
    recovered = await workspace.search(engagement.id, "needle", mode="text")
    assert [match.path for match in recovered.matches] == ["moved.txt"]
    assert calls == 1


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is not installed")
async def test_workspace_text_search_limit_keeps_original_file_count(tmp_path):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    padding = "padding\n" * 3_000
    for index in range(70):
        (root / f"file-{index:02d}.txt").write_text(
            ("needle\n" if index == 0 else "other\n") + padding,
            encoding="utf-8",
        )
    result = await workspace.search(engagement.id, "needle", mode="text", limit=1)
    assert [match.path for match in result.matches] == ["file-00.txt"]
    assert result.scanned_files == 1
    assert result.truncated is True


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is not installed")
async def test_workspace_text_search_uses_python_for_small_files(tmp_path, monkeypatch):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "small.txt").write_text("one needle\n", encoding="utf-8")

    def unexpected_ripgrep(*_args):
        raise AssertionError("small files should use Python without spawning ripgrep")

    monkeypatch.setattr(workspace_module, "_ripgrep_candidates", unexpected_ripgrep)
    result = await workspace.search(engagement.id, "needle", mode="text")
    assert [(match.path, match.line) for match in result.matches] == [("small.txt", 1)]


async def test_workspace_text_search_reads_large_files_and_names_the_rest(
    tmp_path, monkeypatch
):
    _store, _artifacts, platform, workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    monkeypatch.setattr(workspace_module, "MAX_SEARCH_FILE_BYTES", 1_000)
    monkeypatch.setattr(workspace_module, "MAX_SEARCH_LARGE_BYTES", 20_000)
    monkeypatch.setattr(workspace_module, "MAX_SEARCH_LINE_BYTES", 4_000)
    (root / "code.py").write_text("needle = 1\n", encoding="utf-8")
    (root / "app.log").write_bytes(b"entry \xff\n" * 200 + b"a Needle\n")
    (root / "binary.dat").write_bytes(b"needle\n" * 200 + b"\x00")
    (root / "one-line.js").write_bytes(b"needle;" + b"x" * 5_000 + b"\nneedle\n")
    (root / "huge.log").write_bytes(b"needle\n" * 4_000)

    result = (
        await client.get(
            f"/api/v1/engagements/{engagement.id}/workspace/search",
            headers=AUTH,
            params={"query": "needle", "mode": "text"},
        )
    ).json()
    assert [(match["path"], match["line"]) for match in result["matches"]] == [
        ("code.py", 1),
        ("app.log", 201),
        ("one-line.js", 1),
        ("one-line.js", 2),
    ]
    assert result["unsearched_files"] == ["one-line.js", "huge.log"]
    assert result["unsearched_count"] == 2
    assert result["scanned_files"] == 4
    assert result["truncated"] is False


async def test_workspace_text_search_shows_the_text_around_a_match(tmp_path):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "app.min.js").write_text(
        "    start of needle\n  " + "x" * 900 + "Straße before Needle after\n",
        encoding="utf-8",
    )
    result = await workspace.search(engagement.id, "needle", mode="text")
    assert [(match.column, match.preview) for match in result.matches] == [
        (14, "start of needle"),
        (917, "…raße before Needle after"),
    ]


async def test_workspace_upload_success_records_no_handled_exceptions(
    tmp_path, monkeypatch
):
    _store, _artifacts, platform, workspace, engagement, _client = await _services(
        tmp_path
    )
    (platform.workspace_for(engagement.id) / "notes").mkdir()
    recorded: list[tuple[str, str]] = []

    def recorder(feature, event_code, message, exception, *, stage, metadata=None):
        recorded.append((event_code, type(exception).__name__))
        return None

    monkeypatch.setattr("nebula.v3.workspace.record_caught_exception", recorder)

    async def chunks(*values: bytes):
        for value in values:
            yield value

    created = await workspace.upload(engagement.id, "notes/new.txt", chunks(b"first"))
    replaced = await workspace.upload(
        engagement.id,
        "notes/new.txt",
        chunks(b"second"),
        overwrite=True,
        expected_sha256=created.sha256,
    )
    assert replaced.overwritten is True
    assert recorded == []


async def test_workspace_api_runs_filesystem_operations_off_the_event_loop(
    tmp_path, monkeypatch
):
    store, artifacts, platform, workspace, engagement, client = await _services(
        tmp_path
    )
    root = platform.workspace_for(engagement.id)
    (root / "a.txt").write_text("Synthetic workspace output")
    (root / "proof.txt").write_text("Synthetic evidence")
    observed = []

    def guarded(name, function):
        def call(*args, **kwargs):
            with pytest.raises(RuntimeError, match="no running event loop"):
                asyncio.get_running_loop()
            observed.append(name)
            return function(*args, **kwargs)

        return call

    monkeypatch.setattr(os, "scandir", guarded("scan", os.scandir))
    monkeypatch.setattr(os, "fsync", guarded("fsync", os.fsync))
    monkeypatch.setattr(artifacts, "verify", guarded("verify", artifacts.verify))
    open_regular = workspace._open_regular

    class TracedStream:
        def __init__(self, stream):
            self.stream = stream

        def read(self, *args):
            return guarded("read", self.stream.read)(*args)

        def __getattr__(self, name):
            return getattr(self.stream, name)

    async def traced_open(*args):
        stream, metadata = await open_regular(*args)
        return TracedStream(stream), metadata

    monkeypatch.setattr(workspace, "_open_regular", traced_open)
    base = f"/api/v1/engagements/{engagement.id}/workspace"
    responses = [
        await client.get(base, headers=AUTH),
        await client.get(
            f"{base}/search",
            headers=AUTH,
            params={"query": "Synthetic", "mode": "text"},
        ),
        await client.get(f"{base}/preview", headers=AUTH, params={"path": "a.txt"}),
        await client.patch(
            f"{base}/entry", headers=AUTH, json={"path": "a.txt", "new_name": "b.txt"}
        ),
        await client.delete(f"{base}/entry", headers=AUTH, params={"path": "b.txt"}),
        await client.post(f"{base}/promote", headers=AUTH, json={"path": "proof.txt"}),
        await client.post(
            f"{base}/reset", headers=AUTH, json={"engagement_name": engagement.name}
        ),
    ]
    assert all(response.status_code in {200, 201} for response in responses), [
        (response.status_code, response.text) for response in responses
    ]
    assert {"scan", "fsync", "verify", "read"}.issubset(observed)
    assert store.database.pool_snapshot()["checked_out"] == 0


pytestmark = pytest.mark.anyio
