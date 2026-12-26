"""Deployments delete what they created once the running Core no longer uses it."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts/simulation"
sys.path.insert(0, str(SCRIPT_DIR))
cleanup = importlib.import_module("nebula_deploy_cleanup")
spec = importlib.util.spec_from_file_location(
    "simulation_nebula_deployer_cleanup", SCRIPT_DIR / "nebula_deployer.py"
)
assert spec is not None and spec.loader is not None
deployer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deployer)

OLD, LIVE, NEW, STALE = "a" * 40, "b" * 40, "c" * 40, "d" * 40
DEAD_PID = 999_999_999


def _roots(tmp_path: Path, venvs: Path | None = None) -> cleanup.CleanupRoots:
    roots = cleanup.CleanupRoots(
        root=tmp_path,
        candidates=tmp_path / "candidates",
        releases=tmp_path / "releases",
        core_releases=tmp_path / "state/v3/runtime/releases",
        backups=tmp_path / "rollback-backups",
        poetry_virtualenvs=venvs,
    )
    for directory in (
        roots.candidates,
        roots.releases,
        roots.core_releases,
        roots.backups,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    return roots


def _tree(path: Path, *, read_only: bool = False) -> Path:
    (path / "dist").mkdir(parents=True)
    (path / "dist/nebula-core").write_bytes(b"x" * 8192)
    if read_only:
        for item in [path / "dist/nebula-core", path / "dist", path]:
            item.chmod(0o555 if item.is_dir() else 0o444)
    return path


def _plan(roots, **options):
    options.setdefault("references", {})
    options.setdefault("mounts", set())
    options.setdefault("alive", lambda pid: False)
    return {
        (entry.kind, entry.path.name): entry
        for entry in cleanup.plan_cleanup(roots, **options)
    }


def test_versions_in_use_cover_core_and_unfinished_deployment_but_no_rollback():
    record = {
        "active": LIVE,
        "previous": OLD,  # a completed promotion's start is not kept
        "pending": NEW,
        "runtime_deployment": {"state": "complete", "version": LIVE, "previous": OLD},
    }
    status = {
        "api_version": LIVE,
        "target_execution_version": LIVE,
        "resident_versions": [LIVE, STALE],
        "processes": [{"role": "execution", "version": STALE}],
        "projects": [{"runtime_version": STALE, "target_version": LIVE}],
    }

    keep = cleanup.versions_in_use(record, status, host_version=LIVE)

    assert set(keep) == {LIVE, NEW, STALE}
    assert OLD not in keep

    record["runtime_deployment"]["state"] = "waiting_for_handoffs"
    partial = cleanup.versions_in_use(record, {"resident_versions": []}, LIVE)
    assert partial[OLD] == "unfinished deployment's starting release"


def test_plan_deletes_unused_builds_and_keeps_what_core_uses(tmp_path: Path):
    roots = _roots(tmp_path)
    for version in (OLD, LIVE, NEW):
        _tree(roots.releases / version)
        _tree(roots.core_releases / version)
    _tree(roots.candidates / NEW)
    (roots.releases / "notes").mkdir()
    (roots.releases / STALE).symlink_to(roots.releases / LIVE)
    (roots.core_releases / ".staging-x").mkdir()
    (roots.releases / f".{NEW}.{DEAD_PID}.new").mkdir()
    (roots.releases / f".{OLD}.{os.getpid()}.new").mkdir()
    (tmp_path / f".source-{NEW}.{DEAD_PID}.tar").write_bytes(b"tar")
    (tmp_path / f".deployer-state.json.{DEAD_PID}.tmp").write_text("{}")
    (tmp_path / "deployer-state.json").write_text("{}")

    plan = _plan(
        roots, keep_versions={LIVE: "API version", NEW: "pending"}, snapshots=False
    )

    deleted = {key for key, entry in plan.items() if entry.action == "delete"}
    assert deleted == {
        ("release", OLD),
        ("core_release", OLD),
        ("candidate", NEW),
        ("release_staging", f".{NEW}.{DEAD_PID}.new"),
        ("source_archive", f".source-{NEW}.{DEAD_PID}.tar"),
        ("state_temporary", f".deployer-state.json.{DEAD_PID}.tmp"),
    }
    assert plan[("release", LIVE)].reason == "API version"
    assert plan[("release", "notes")].reason == "unfamiliar name needs review"
    assert plan[("release", STALE)].reason == "symlink needs review"
    assert plan[("core_release", ".staging-x")].action == "keep"
    assert plan[("release_staging", f".{OLD}.{os.getpid()}.new")].action == "keep"
    assert ("release", "deployer-state.json") not in plan


def test_unknown_core_versions_keep_every_release(tmp_path: Path):
    roots = _roots(tmp_path)
    _tree(roots.releases / OLD)
    _tree(roots.core_releases / OLD)

    plan = _plan(roots, keep_versions=None, snapshots=False)

    assert plan[("release", OLD)].action == "keep"
    assert plan[("core_release", OLD)].action == "keep"


def test_paths_a_running_process_uses_are_never_deleted(tmp_path: Path):
    roots = _roots(tmp_path)
    _tree(roots.releases / OLD)
    _tree(roots.candidates / NEW)
    references = {
        str(roots.releases / OLD / "dist/nebula-core"): {4242},
        str(roots.candidates / NEW): {77},  # a shell's working directory
        "/": {1},
    }

    plan = _plan(roots, keep_versions={}, snapshots=False, references=references)

    assert plan[("release", OLD)].action == "keep"
    assert plan[("release", OLD)].reason == "in use by a running process"
    assert plan[("release", OLD)].pids == [4242]
    assert plan[("candidate", NEW)].pids == [77]


def test_a_symlinked_parent_does_not_hide_what_is_in_use(tmp_path: Path):
    real = _roots(tmp_path / "disk/nebula")
    (tmp_path / "srv").symlink_to(tmp_path / "disk")
    _tree(real.releases / OLD)
    _tree(real.releases / STALE)
    (real.backups / "pre-1").mkdir()
    requested = tmp_path / "srv/nebula/rollback-backups/pre-1"

    plan = _plan(
        _roots(tmp_path / "srv/nebula"),
        keep_versions={},
        snapshots=True,
        keep_snapshots=(requested,),
        # /proc names the resolved path.
        references={str(real.releases / OLD / "dist/nebula-core"): {41}},
    )

    assert plan[("release", OLD)].reason == "in use by a running process"
    assert plan[("release", STALE)].action == "delete"
    assert plan[("snapshot", "pre-1")].action == "keep"


def test_mount_points_need_review(tmp_path: Path):
    roots = _roots(tmp_path)
    _tree(roots.releases / OLD)

    plan = _plan(
        roots,
        keep_versions={},
        snapshots=False,
        mounts={str(roots.releases / OLD / "dist")},
    )

    assert plan[("release", OLD)].reason == "mount point needs review"


def test_snapshots_go_after_a_promotion_except_this_runs_requested_backup(
    tmp_path: Path,
):
    roots = _roots(tmp_path)
    requested = roots.backups / f"operator-pre-{NEW}-200"
    for name in (requested.name, f"pre-{OLD}-100", f"initial-{OLD}", "post-150"):
        (roots.backups / name).mkdir()
    (roots.backups / "manual-copy").mkdir()
    (roots.backups / f".pre-x.{DEAD_PID}.partial").mkdir()

    untouched = _plan(roots, keep_versions={}, snapshots=False)
    assert all(
        entry.action == "keep"
        for (kind, _), entry in untouched.items()
        if kind == "snapshot"
    )

    plan = _plan(roots, keep_versions={}, snapshots=True, keep_snapshots=[requested])
    deleted = {name for (_, name), entry in plan.items() if entry.action == "delete"}
    assert deleted == {
        f"pre-{OLD}-100",
        f"initial-{OLD}",
        "post-150",
        f".pre-x.{DEAD_PID}.partial",
    }
    assert plan[("snapshot", "manual-copy")].reason == "unfamiliar name needs review"

    held = _plan(roots, keep_versions={}, snapshots=True, hold_snapshots="unverified")
    assert held[("snapshot", "post-150")].reason == "unverified"


def test_candidate_poetry_environments_are_matched_exactly(tmp_path: Path):
    venvs = tmp_path / "virtualenvs"
    venvs.mkdir()
    roots = _roots(tmp_path, venvs)
    _tree(roots.candidates / NEW)
    removed_earlier = cleanup.poetry_env_name(roots.candidates / OLD)
    current = cleanup.poetry_env_name(roots.candidates / NEW)
    developer = cleanup.poetry_env_name(tmp_path / "dev/nebula")
    for name in (
        f"{current}-py3.11",
        f"{removed_earlier}-py3.12",
        f"{developer}-py3.11",
    ):
        (venvs / name).mkdir()

    plan = _plan(roots, keep_versions={}, snapshots=False)
    pruned = _plan(roots, keep_versions={}, snapshots=False, venv_shas=[OLD])

    assert {name for (kind, name) in plan if kind == "candidate_venv"} == {
        f"{current}-py3.11"
    }
    assert {name for (kind, name) in pruned if kind == "candidate_venv"} == {
        f"{current}-py3.11",
        f"{removed_earlier}-py3.12",
    }


def test_execute_removes_read_only_trees_and_reports_sizes(tmp_path: Path):
    roots = _roots(tmp_path)
    old = _tree(roots.releases / OLD, read_only=True)
    live = _tree(roots.releases / LIVE)
    entries = cleanup.plan_cleanup(
        roots,
        keep_versions={LIVE: "API version"},
        snapshots=False,
        references={},
        mounts=set(),
    )

    dry = cleanup.execute_cleanup(entries, delete=False)
    assert dry["status"] == "dry_run" and old.exists()
    assert dry["would_remove"][0]["path"] == str(old)
    assert dry["bytes_reclaimable"] >= 8192

    result = cleanup.execute_cleanup(entries)
    assert result["status"] == "complete"
    assert not old.exists() and live.exists()
    assert result["removed"][0]["bytes"] >= 8192
    assert result["kept"][0]["path"] == str(live)


def test_a_failed_removal_is_reported_not_raised(tmp_path: Path):
    roots = _roots(tmp_path)
    _tree(roots.releases / OLD)
    entries = cleanup.plan_cleanup(
        roots, keep_versions={}, snapshots=False, references={}, mounts=set()
    )

    def refuse(path):
        raise OSError("busy")

    result = cleanup.execute_cleanup(entries, remove=refuse)

    assert result["status"] == "incomplete"
    assert result["failed"][0]["error"] == "busy"
    assert result["removed"] == []


@pytest.fixture
def deployer_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    roots = _roots(tmp_path)
    current = tmp_path / "current"
    current.symlink_to(roots.releases / LIVE)
    monkeypatch.setattr(deployer, "cleanup_roots", lambda: roots)
    monkeypatch.setattr(deployer, "CURRENT", current)
    monkeypatch.setattr(deployer, "STATE", tmp_path / "deployer-state.json")
    monkeypatch.setattr(deployer, "DEPLOYMENT_RECORDS", tmp_path / "records")
    monkeypatch.setattr(deployer, "remove_candidate_worktree", lambda path: None)
    monkeypatch.setattr(deployer, "run", lambda *args, **kwargs: "")
    return roots


def test_prune_is_a_dry_run_until_delete(deployer_host, monkeypatch):
    roots = deployer_host
    for version in (OLD, LIVE):
        _tree(roots.releases / version)
    _tree(roots.candidates / OLD)
    (roots.backups / f"pre-{OLD}-1").mkdir()
    deployer.atomic_json(
        deployer.STATE, {"deployment_mode": "supervisor", "active": LIVE}
    )
    status = {
        "api_version": LIVE,
        "target_execution_version": LIVE,
        "resident_versions": [LIVE],
        "processes": [],
        "projects": [],
    }
    monkeypatch.setattr(
        deployer, "api", lambda: type("Core", (), {"read": lambda self, path: status})()
    )

    dry = deployer.prune_artifacts(delete=False)
    assert dry["status"] == "dry_run"
    assert {Path(item["path"]).name for item in dry["would_remove"]} == {
        OLD,
        f"pre-{OLD}-1",
    } and len(dry["would_remove"]) == 3
    assert (roots.releases / OLD).exists()
    assert "artifact_cleanup" not in deployer.state()

    result = deployer.prune_artifacts(delete=True)
    assert result["status"] == "complete"
    assert sorted(path.name for path in roots.releases.iterdir()) == [LIVE]
    assert list(roots.candidates.iterdir()) == []
    assert list(roots.backups.iterdir()) == []
    recorded = deployer.state()["artifact_cleanup"]
    assert {item["kind"] for item in recorded["removed"]} == {
        "release",
        "candidate",
        "snapshot",
    }
    receipts = list((deployer_host.root / "records").iterdir())
    assert json.loads(receipts[0].read_text())["bytes_removed"] > 0


def test_a_snapshot_removed_through_a_symlink_leaves_the_record(
    deployer_host, tmp_path, monkeypatch
):
    snapshot = deployer_host.backups / "pre-1"
    snapshot.mkdir()
    linked = tmp_path / "linked-backups"
    linked.symlink_to(deployer_host.backups)
    monkeypatch.setattr(
        deployer,
        "cleanup_roots",
        lambda: dataclasses.replace(deployer_host, backups=linked),
    )
    deployer.atomic_json(deployer.STATE, {"rollback_backup": str(linked / "pre-1")})

    deployer.deployment_cleanup(snapshots=True)

    assert not snapshot.exists()
    assert "rollback_backup" not in deployer.state()


def test_unreadable_deployment_status_keeps_every_release(deployer_host, monkeypatch):
    roots = deployer_host
    _tree(roots.releases / OLD)
    _tree(roots.candidates / OLD)
    deployer.atomic_json(
        deployer.STATE, {"deployment_mode": "supervisor", "active": LIVE}
    )

    def unreachable():
        raise OSError("Core is restarting")

    monkeypatch.setattr(deployer, "api", unreachable)

    result = deployer.deployment_cleanup(snapshots=False)

    assert (roots.releases / OLD).exists()
    assert not (roots.candidates / OLD).exists()
    assert result["versions"] == "unknown: every release was kept"


def test_failed_prepare_still_removes_its_candidate(deployer_host, monkeypatch):
    roots = deployer_host
    _tree(roots.candidates / NEW)

    def failing_build(**_):
        raise RuntimeError("ui build failed")

    monkeypatch.setattr(deployer, "_prepare", failing_build)

    with pytest.raises(RuntimeError, match="ui build failed"):
        deployer.prepare()

    assert list(roots.candidates.iterdir()) == []


def test_a_requested_backup_survives_a_promotion_resumed_without_the_flag(
    deployer_host, monkeypatch
):
    outcomes = [RuntimeError("Core kept failing"), "waiting_for_handoffs", "promoted"]

    class Staged:
        def __init__(self, record):
            self.record = record

        def promote(self, version):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            if outcome == "promoted":
                self.record["pending"] = None
                deployer.atomic_json(deployer.STATE, self.record)
            return {"status": outcome, "commit": version}

    monkeypatch.setattr(deployer, "BACKUPS", deployer_host.backups)
    monkeypatch.setattr(deployer, "staged_deployer", Staged)
    monkeypatch.setattr(deployer, "_core_versions", lambda _record: {})
    monkeypatch.setattr(deployer, "configured_postgres", lambda _file: {"x": "y"})
    monkeypatch.setattr(
        deployer,
        "snapshot_postgres",
        lambda directory, _settings: (directory / "postgresql.dump").write_text("d"),
    )
    deployer.atomic_json(
        deployer.STATE, {"deployment_mode": "supervisor", "pending": NEW}
    )

    def backups():
        return [item.name for item in deployer.BACKUPS.glob("operator-pre-*")]

    with pytest.raises(RuntimeError, match="kept failing"):
        deployer.promote(backup=True)
    taken = backups()
    assert len(taken) == 1
    deployer.prune_artifacts(delete=True)
    assert backups() == taken
    for status in ("waiting_for_handoffs", "promoted"):
        assert deployer.promote()["status"] == status
        assert backups() == taken

    # The next promotion takes no backup and removes this one, as documented.
    deployer.atomic_json(deployer.STATE, {**deployer.state(), "pending": LIVE})
    outcomes.append("promoted")
    deployer.promote()
    assert backups() == []
    assert "operator_backups" not in deployer.state()
