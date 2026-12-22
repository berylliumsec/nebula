"""Podman store identity: which store may prove that a container is gone."""

import pytest

from nebula.v3.podman_memory import store_identity


@pytest.fixture
def info(tmp_path):
    (tmp_path / "db.sql").touch()
    return {
        "host": {"serviceIsRemote": False, "security": {"rootless": True}},
        "store": {"graphRoot": str(tmp_path), "transientStore": False},
    }


def test_identity_is_stable_and_recovery_never_marks_a_store(info, tmp_path):
    assert store_identity(info) is None
    marked = store_identity(info, create=True)
    assert marked.startswith("podman:")
    assert store_identity(info) == store_identity(info, create=True) == marked
    assert not [path for path in tmp_path.iterdir() if path.name.endswith(".tmp")]


def test_a_reset_store_at_the_same_path_is_a_different_authority(info, tmp_path):
    marked = store_identity(info, create=True)
    (tmp_path / ".nebula-memory-authority").unlink()
    assert store_identity(info) is None
    assert store_identity(info, create=True) != marked


@pytest.mark.parametrize(
    "section, change",
    [
        ("host", {"serviceIsRemote": True}),
        ("host", {"security": {"rootless": False}}),
        ("store", {"transientStore": True}),
        ("store", {"graphRoot": "/nonexistent-podman-store"}),
    ],
)
def test_stores_that_cannot_prove_cleanup_have_no_identity(info, section, change):
    info[section].update(change)
    assert store_identity(info, create=True) is None
