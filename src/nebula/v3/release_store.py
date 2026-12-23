"""Verify and retain immutable worker assets outside a replaceable desktop."""

from __future__ import annotations

import hashlib
import errno
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time

from .deployment_protocol import ReleaseManifest

MANIFEST_NAME = "nebula-runtime.json"
# Longer than any supported kernel's file timestamp granularity.
SETTLED_NS = 100_000_000


class ReleaseIntegrityError(ValueError):
    pass


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _read_manifest(directory: Path, expected_sha256: str) -> ReleaseManifest:
    if directory.is_symlink() or not directory.is_dir():
        raise ReleaseIntegrityError(
            "runtime bundle root must be a retained directory, not a symlink"
        )
    path = directory / MANIFEST_NAME
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024**2:
        raise ReleaseIntegrityError("runtime bundle manifest is missing or invalid")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ReleaseIntegrityError(
            "runtime bundle manifest checksum differs from the accepted artifact"
        )
    return ReleaseManifest.model_validate_json(raw)


def _inspect(directory: Path, manifest: ReleaseManifest) -> tuple[str, int]:
    """Refuse symlinked or irregular assets; identify the rest without reading them.

    The kernel moves an inode's ctime on every write, chmod, rename or
    timestamp change and offers no call to set it, so an equal identity means
    unchanged contents. Also returns the newest ctime.
    """
    identity, newest = hashlib.sha256(), 0
    checked = {directory}
    for relative in sorted(manifest.files):
        selected = directory / relative
        current = selected.parent
        while current not in checked:
            if current.is_symlink():
                raise ReleaseIntegrityError(
                    "runtime bundles cannot contain symlinked assets"
                )
            checked.add(current)
            current = current.parent
        try:
            details = os.lstat(selected)
        except (FileNotFoundError, NotADirectoryError):
            details = None
        if details is not None and stat.S_ISLNK(details.st_mode):
            raise ReleaseIntegrityError(
                "runtime bundles cannot contain symlinked assets"
            )
        if details is None or not stat.S_ISREG(details.st_mode):
            raise ReleaseIntegrityError(
                "runtime bundle asset checksum failed: " + relative
            )
        newest = max(newest, details.st_ctime_ns)
        identity.update(
            repr(
                (
                    relative,
                    details.st_ino,
                    details.st_size,
                    details.st_mtime_ns,
                    details.st_ctime_ns,
                )
            ).encode()
        )
    return identity.hexdigest(), newest


def _receipt(directory: Path) -> Path | None:
    """Where a retained release's completed check is remembered, if anywhere."""
    receipts = directory.parent.with_name(directory.parent.name + "-verified")
    try:
        details = os.lstat(receipts)
    except FileNotFoundError:
        # diagnostic-expected: only a release store keeps receipts; other bundles are always read in full.
        return None
    if (
        not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.getuid()
        or details.st_mode & 0o077
    ):
        return None
    return receipts / (directory.name + ".json")


def _receipt_value(manifest_sha256: str, identity: str) -> dict | None:
    """A receipt lasts one host boot: a power loss can lose unflushed contents."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        # diagnostic-expected: a host without a boot identity always reads every asset.
        return None
    return {"manifest_sha256": manifest_sha256, "files": identity, "boot": boot}


def _remember(directory: Path, manifest_sha256: str, identity: str) -> None:
    receipt = _receipt(directory)
    value = _receipt_value(manifest_sha256, identity)
    if receipt is None or value is None:
        return
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(dir=receipt.parent)
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output)
        os.replace(temporary, receipt)
    except OSError:
        # diagnostic-expected: without a receipt the next check reads every asset again.
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _remembered(directory: Path, manifest_sha256: str, identity: str) -> bool:
    receipt = _receipt(directory)
    if receipt is None:
        return False
    try:
        value = json.loads(receipt.read_bytes())
    except (OSError, ValueError):
        # diagnostic-expected: a missing or torn receipt means every asset is read.
        return False
    return value is not None and value == _receipt_value(manifest_sha256, identity)


class ReleaseStore:
    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        receipts = self.root.with_name(self.root.name + "-verified")
        receipts.mkdir(exist_ok=True, mode=0o700)

    @staticmethod
    def verify(directory: Path, *, expected_manifest_sha256: str) -> ReleaseManifest:
        """Check a bundle against its manifest.

        Reading every asset takes seconds, and one Core start checks the same
        release many times across processes. A retained release is therefore
        read in full once, and again only after any of its files changed.
        """
        manifest = _read_manifest(directory, expected_manifest_sha256)
        identity, newest = _inspect(directory, manifest)
        if _remembered(directory, expected_manifest_sha256, identity):
            return manifest
        started = time.time_ns()
        for relative, expected in manifest.files.items():
            if _hash_file(directory / relative) != expected:
                raise ReleaseIntegrityError(
                    "runtime bundle asset checksum failed: " + relative
                )
        # A write in the same clock tick as an asset's last change could keep
        # its ctime, so only assets that were already settled are remembered.
        if started - newest > SETTLED_NS and _inspect(directory, manifest) == (
            identity,
            newest,
        ):
            _remember(directory, expected_manifest_sha256, identity)
        return manifest

    def install(
        self, source: Path, *, expected_manifest_sha256: str
    ) -> tuple[ReleaseManifest, Path]:
        source = source.expanduser().resolve(strict=True)
        if self.root == source or self.root.is_relative_to(source):
            raise ReleaseIntegrityError(
                "retained runtimes must live outside the replaceable application"
            )
        # Only the retained copy is ever run, so its bytes are what is checked.
        manifest = _read_manifest(source, expected_manifest_sha256)
        destination = self.root / manifest.version
        if destination.exists():
            installed = self.verify(
                destination, expected_manifest_sha256=expected_manifest_sha256
            )
            if installed != manifest:
                raise ReleaseIntegrityError(
                    "a resident runtime version cannot be replaced in place"
                )
            # The source is never read here: nothing from it is used.
            return installed, destination
        _inspect(source, manifest)
        temporary = Path(tempfile.mkdtemp(prefix=".staging-", dir=self.root))
        try:
            for relative in [*manifest.files, MANIFEST_NAME]:
                target = temporary / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / relative, target)
                executable = bool((source / relative).stat().st_mode & 0o111)
                target.chmod(0o555 if executable else 0o444)
            time.sleep(SETTLED_NS / 1e9)  # lets this check be remembered
            self.verify(temporary, expected_manifest_sha256=expected_manifest_sha256)
            for directory, _children, _files in os.walk(temporary, topdown=False):
                Path(directory).chmod(0o555)
            try:
                temporary.rename(destination)
            except OSError as error:
                if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                    raise
                # diagnostic-expected: concurrent staging accepts identical immutable assets.
                self.verify(
                    destination, expected_manifest_sha256=expected_manifest_sha256
                )
            else:
                # Renaming the directory leaves every file's identity as checked.
                staged, retained = _receipt(temporary), _receipt(destination)
                if staged is not None and retained is not None:
                    try:
                        os.replace(staged, retained)
                    except OSError:
                        # diagnostic-expected: without a receipt the next check reads every asset again.
                        pass
            return manifest, destination
        finally:
            if (staged := _receipt(temporary)) is not None:
                staged.unlink(missing_ok=True)
            if temporary.exists():
                for directory, _children, _files in os.walk(temporary):
                    Path(directory).chmod(0o700)
                shutil.rmtree(temporary)

    def retained(self) -> list[tuple[ReleaseManifest, Path]]:
        result = []
        for directory in sorted(self.root.iterdir()):
            path = directory / MANIFEST_NAME
            if directory.is_dir() and not directory.is_symlink() and path.is_file():
                result.append(
                    (
                        self.verify(
                            directory, expected_manifest_sha256=_hash_file(path)
                        ),
                        directory,
                    )
                )
        return result
