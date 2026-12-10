"""Private local discovery; viewer pipes never own the runtime's lifetime."""

from __future__ import annotations

from contextlib import contextmanager
import hmac
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import httpx

from .process_identity import same_process
from .release_store import MANIFEST_NAME, ReleaseStore
from .runtime_bundle import build_source_bundle

DESKTOP_PROTOCOL = "nebula-desktop-runtime-v1"
CONNECTION_NAME = "connection.json"


def private_directory(path: Path) -> Path:
    if path.is_symlink():
        raise ValueError("Runtime directories cannot be symlinks")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    details = path.stat()
    if details.st_uid != os.getuid() or details.st_mode & 0o077:
        raise ValueError(
            f"Runtime directory must be owned by this user and private: {path}"
        )
    return path


def runtime_root(data_root: Path) -> Path:
    return private_directory(private_directory(data_root) / "runtime")


def read_private(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        details = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_uid != os.getuid()
            or details.st_mode & 0o077
            or details.st_size > 65536
        ):
            raise ValueError(
                "Runtime discovery and credentials must be private regular files"
            )
        return stream.read(65537)


def write_private(path: Path, value: bytes) -> None:
    descriptor, name = tempfile.mkstemp(prefix=".private-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def operator_token(
    data_root: Path, requested: str | None = None, *, adopt_legacy: bool = False
) -> str:
    path = runtime_root(data_root) / "operator-token"
    try:
        token = read_private(path).decode().strip()
    except FileNotFoundError:
        if not adopt_legacy and (
            (data_root / "nebula.db").exists() or os.getenv("NEBULA_V3_DATABASE_URL")
        ):
            raise ValueError(
                "This existing or external database needs a coordinated legacy restart. "
                "Stop every legacy Core using it, then run nebula-core runtime-adopt "
                "--confirm-core-stopped --data-dir <the same directory>. No data will be copied or reset."
            )
        token = requested or secrets.token_urlsafe(32)
        if len(token) < 32:
            raise ValueError(
                "A Core administration token requires at least 32 characters"
            )
        try:
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except FileExistsError:
            # diagnostic-expected: another initializer won exclusive token creation; reread its private completed token.
            return operator_token(data_root, requested, adopt_legacy=adopt_legacy)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(token + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    if len(token) < 32 or (
        requested is not None and not hmac.compare_digest(requested, token)
    ):
        raise ValueError(
            "Existing Core uses a different administration credential; reconnect with that credential"
        )
    return token


@contextmanager
def startup_lock(data_root: Path):
    import fcntl

    path = runtime_root(data_root) / "launcher.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        details = os.fstat(descriptor)
        if (
            details.st_uid != os.getuid()
            or details.st_mode & 0o077
            or not stat.S_ISREG(details.st_mode)
        ):
            raise ValueError("Runtime launch lock is not private")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def discovery(data_root: Path) -> dict | None:
    try:
        value = json.loads(read_private(runtime_root(data_root) / CONNECTION_NAME))
    except FileNotFoundError:
        # diagnostic-expected: absence of a discovery file means no published Core connection.
        return None
    if (
        not isinstance(value, dict)
        or value.get("protocol") != DESKTOP_PROTOCOL
        or value.get("data_root") != str(data_root.resolve())
        or type(value.get("pid")) is not int
        or not isinstance(value.get("process_birth"), str)
        or not isinstance(value.get("endpoint"), str)
    ):
        raise ValueError("Runtime discovery is invalid; preserve it for recovery")
    return value


def health(connection: dict, token: str, *, timeout: float = 2) -> dict:
    with httpx.Client(
        trust_env=False, timeout=timeout, follow_redirects=False
    ) as client:
        response = client.get(
            connection["endpoint"] + "/health",
            headers={"Authorization": "Bearer " + token},
        )
        response.raise_for_status()
        value = response.json()
    if value.get("status") not in {"ok", "starting", "degraded"}:
        raise ValueError("The discovered Core returned an invalid health response")
    return value


def packaged_bundle() -> tuple[Path, str] | None:
    executable = Path(sys.executable).resolve()
    configured = os.getenv("NEBULA_RUNTIME_BUNDLE")
    candidates = ([Path(configured)] if configured else []) + [
        executable.parent.parent,
        executable.parent / "nebula-runtime",
        executable.parent.parent / "lib/Nebula/nebula-runtime",
        # AppImage keeps the verified runtime outside linuxdeploy's ELF scan.
        executable.parent.parent / "share/Nebula/nebula-runtime",
    ]
    if getattr(sys, "frozen", False):
        frozen_root = getattr(sys, "_MEIPASS", None)
        if frozen_root is not None:
            candidates.append(Path(frozen_root) / "nebula-runtime")
    for candidate in candidates:
        if (candidate / MANIFEST_NAME).is_file():
            digest = (candidate / "nebula-runtime.sha256").read_text().strip()
            ReleaseStore.verify(candidate, expected_manifest_sha256=digest)
            return candidate, digest
    return None


def retain_bundle(
    data_root: Path, *, static_dir: Path | None = None
) -> tuple[Path, str]:
    bundled = packaged_bundle()
    if bundled is not None:
        source, digest = bundled
        _, installed = ReleaseStore(runtime_root(data_root) / "releases").install(
            source, expected_manifest_sha256=digest
        )
        return installed, digest
    if getattr(sys, "frozen", False):
        raise ValueError("The installed Core is missing its verified runtime bundle")
    source_package = Path(__file__).resolve().parents[1]
    frontend = static_dir or Path(
        os.getenv("NEBULA_V3_UI_DIR", source_package.parents[1] / "ui/dist")
    )
    staging = Path(
        tempfile.mkdtemp(prefix="bundle-source-", dir=runtime_root(data_root))
    )
    try:
        if not frontend.is_dir() and static_dir is None:
            # Headless Core deliberately needs no frontend development build.
            frontend = staging / "headless-ui"
            frontend.mkdir()
            (frontend / "index.html").write_text(
                "<!doctype html><title>Nebula Core</title><p>Nebula Core is running. Connect with a paired client.</p>"
            )
        _, digest = build_source_bundle(source_package, frontend, staging / "payload")
        _, installed = ReleaseStore(runtime_root(data_root) / "releases").install(
            staging / "payload", expected_manifest_sha256=digest
        )
        return installed, digest
    finally:
        import shutil

        shutil.rmtree(staging)


def desktop_connection(
    data_root: Path, *, static_dir: Path | None = None, timeout: float = 60
) -> dict:
    if not sys.platform.startswith("linux"):
        raise ValueError(
            "Independent local Core startup currently requires Linux pidfd support; configure a remote Core on this platform"
        )
    data_root = data_root.expanduser().resolve()
    with startup_lock(data_root):
        token = operator_token(data_root)
        existing = discovery(data_root)
        if existing is not None and same_process(
            existing["pid"], existing["process_birth"]
        ):
            frame = connection_frame(existing, token)
            health(existing, token)
            return frame
        bundle, digest = retain_bundle(data_root, static_dir=static_dir)
        startup_id = str(uuid4())
        # A restarted supervisor keeps the same listener address. A PyInstaller
        # one-file bootloader has a different PID from the actual service, so
        # startup authentication uses this private nonce plus kernel identity.
        requested_port = connection_frame(existing, token)["port"] if existing else 0
        log_path = runtime_root(data_root) / "supervisor.log"
        descriptor = os.open(
            log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "ab") as output:
            from .runtime_processes import detached_worker_environment

            process = subprocess.Popen(
                [
                    str(bundle / "bin/nebula-core"),
                    "runtime-service",
                    "--data-dir",
                    str(data_root),
                    "--bundle",
                    str(bundle),
                    "--manifest-sha256",
                    digest,
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(requested_port),
                    "--startup-id",
                    startup_id,
                ],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
                cwd=data_root,
                env=detached_worker_environment(bundle),
            )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            candidate = discovery(data_root)
            if (
                candidate
                and candidate.get("startup_id") == startup_id
                and same_process(candidate["pid"], candidate["process_birth"])
            ):
                try:
                    frame = connection_frame(candidate, token)
                    health(candidate, token)
                    return frame
                except (httpx.HTTPError, ValueError):
                    # diagnostic-expected: bounded startup polling retries unpublished or not-yet-healthy connections.
                    pass
            if process.poll() is not None:
                raise RuntimeError(
                    f"Core startup failed; private diagnostics: {log_path}"
                )
            time.sleep(0.05)
        # A service may already have admitted work. A viewer timeout must not
        # signal it or discard its discovery state.
        raise TimeoutError(
            f"Core is still starting; retry connection. Private diagnostics: {log_path}"
        )


def connection_frame(value: dict, token: str) -> dict:
    from urllib.parse import urlsplit

    endpoint = urlsplit(value["endpoint"])
    if (
        endpoint.scheme != "http"
        or endpoint.hostname != "127.0.0.1"
        or not endpoint.port
    ):
        raise ValueError(
            "Desktop discovery requires an authenticated loopback endpoint"
        )
    return {
        "protocol": DESKTOP_PROTOCOL,
        "host": "127.0.0.1",
        "port": endpoint.port,
        "ipc_token": token,
    }


# Workers that start or retire move the deployment revision while a shutdown
# waits for the host. Such a refusal proves nothing changed, so runtime-stop
# reads the new revision and asks again until the deployment settles.
SHUTDOWN_SETTLE_SECONDS = 60


def _changed_before_shutdown(receipt: dict) -> bool:
    result = receipt.get("result")
    return (
        receipt.get("state") == "failed"
        and isinstance(result, dict)
        and result.get("error_type") == "DeploymentChanged"
    )


def shutdown_runtime(
    data_root: Path,
    *,
    timeout: float = 30,
    settle_timeout: float = SHUTDOWN_SETTLE_SECONDS,
) -> dict:
    value = discovery(data_root)
    if value is None or not same_process(value["pid"], value["process_birth"]):
        raise RuntimeError(
            "Core supervisor is unavailable; reconnect before requesting shutdown so retained workers can be verified"
        )
    token = operator_token(data_root)
    with httpx.Client(trust_env=False, timeout=timeout) as client:
        headers = {"Authorization": "Bearer " + token}
        settled = time.monotonic() + settle_timeout
        while True:
            status = client.get(
                value["endpoint"] + "/deployment/status", headers=headers
            )
            status.raise_for_status()
            response = client.post(
                value["endpoint"] + "/deployment/operations",
                headers=headers,
                json={
                    "operation_id": str(uuid4()),
                    "action": "shutdown",
                    "parameters": {"expected_revision": status.json()["revision"]},
                },
            )
            response.raise_for_status()
            receipt = response.json()
            deadline = time.monotonic() + timeout
            while receipt.get("state") == "running" and time.monotonic() < deadline:
                time.sleep(0.1)
                response = client.get(
                    value["endpoint"]
                    + "/deployment/operations/"
                    + receipt["operation_id"],
                    headers=headers,
                )
                response.raise_for_status()
                receipt = response.json()
            if not _changed_before_shutdown(receipt) or time.monotonic() >= settled:
                break
            time.sleep(0.5)
        if receipt.get("state") != "succeeded":
            result = receipt.get("result")
            reason = None
            if isinstance(result, dict):
                # An uncertain receipt keeps a refusal's text as its reason; a
                # rejected one proved no effect and states it as its detail.
                reason = result.get("reason") or (
                    result.get("detail") if receipt.get("state") == "failed" else None
                )
            raise RuntimeError(
                "Core shutdown needs attention: "
                + (f"{reason} " if isinstance(reason, str) and reason else "")
                + (
                    f"(Core workers kept starting or stopping for {settle_timeout:g} s; "
                    "retry once they settle.) "
                    if _changed_before_shutdown(receipt)
                    else ""
                )
                + "Receipt "
                + str(receipt.get("operation_id"))
                + ": "
                + json.dumps(result)
            )
        while same_process(value["pid"], value["process_birth"]):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    "Core accepted shutdown but has not exited; saved work remains authoritative"
                )
            time.sleep(0.1)
        return {**receipt, "observed_state": "stopped"}
