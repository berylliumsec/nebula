"""Build, audit, and place the target-triple Nebula Core sidecar for Tauri 2."""

from __future__ import annotations

import json
import importlib
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# ``python scripts/build_nebula_core.py`` puts the scripts directory, rather
# than the repository root, on sys.path.  Keep direct invocation equivalent to
# the supported ``python -m scripts.build_nebula_core`` form used by CI.
if __package__ in {None, ""}:
    repository_root = str(Path(__file__).resolve().parents[1])
    if repository_root not in sys.path:
        sys.path.insert(0, repository_root)

from scripts.generate_third_party_notices import generate_notices
from scripts.build_product_knowledge import ensure as ensure_product_knowledge
from scripts.nebula3_version import check_versions
from scripts.package_audit import (
    FORBIDDEN_MODULES,
    inspect_pyinstaller_binary,
    inspect_pyinstaller_directory,
)


REQUIRED_RUNTIME_IMPORTS = (
    "playwright.sync_api",
    "psycopg",
    "psycopg_binary",
    "sqlalchemy.dialects.postgresql.psycopg",
    "sqlalchemy.ext.asyncio",
    "sqlalchemy.dialects.sqlite.aiosqlite",
    "aiosqlite",
    "greenlet",
)


def require_runtime_imports() -> None:
    """Fail before freezing when the Poetry environment is out of date."""

    missing: list[str] = []
    for module in REQUIRED_RUNTIME_IMPORTS:
        try:
            importlib.import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name and (exc.name == module or module.startswith(f"{exc.name}.")):
                missing.append(module)
                continue
            raise
    if missing:
        raise RuntimeError(
            "required Core dependencies are not installed: "
            f"{', '.join(missing)}; run `poetry install --with dev` and rebuild"
        )


def macos_codesign_arguments(
    *, platform: str, distribution: str, identity: str | None
) -> list[str]:
    """Return PyInstaller signing arguments for embedded Mach-O binaries."""

    if platform != "darwin":
        return []
    configured = (identity or "").strip()
    if distribution in {"direct", "managed"} and not configured:
        raise RuntimeError(
            "APPLE_SIGNING_IDENTITY is required before freezing a macOS release Core"
        )
    return ["--codesign-identity", configured] if configured else []


def target_triple() -> str:
    configured = os.getenv("NEBULA_BUILD_TARGET")
    if configured:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", configured):
            raise ValueError("NEBULA_BUILD_TARGET must be a target triple")
        return configured
    output = subprocess.check_output(["rustc", "-vV"], text=True)
    for line in output.splitlines():
        if line.startswith("host: "):
            return line.removeprefix("host: ").strip()
    raise RuntimeError("rustc did not report a host target triple")


def git_commit(root: Path) -> str:
    configured = os.getenv("NEBULA_BUILD_COMMIT")
    if configured:
        return configured.strip()
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(
            "NEBULA_BUILD_COMMIT is required outside a Git checkout"
        ) from exc


def write_build_metadata(
    destination: Path, *, version: str, target: str, root: Path
) -> dict[str, str]:
    timestamp = os.getenv("NEBULA_BUILD_TIMESTAMP") or datetime.now(
        timezone.utc
    ).isoformat().replace("+00:00", "Z")
    metadata = {
        "version": version,
        "commit": git_commit(root),
        "target": os.getenv("NEBULA_BUILD_TARGET", target),
        "build_timestamp": timestamp,
        "distribution_channel": os.getenv("NEBULA_DISTRIBUTION_CHANNEL", "qa"),
    }
    if any(not value.strip() for value in metadata.values()):
        raise RuntimeError("Nebula build metadata values must not be empty")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return metadata


def run_pyinstaller_builds(builds: dict[str, list[str]], *, root: Path) -> None:
    """Run independent PyInstaller builds at the same time.

    Each build already has its own spec file (``--name``), work directory
    (``build/<name>``) and output (``dist/<name>``). ``--clean`` also empties
    PyInstaller's binary cache, which is shared per user by default, so each
    build gets a private cache directory: one build's clean can then never
    delete a file the other is reading or writing. Every build is waited for;
    the first failure is raised after both have ended.
    """

    processes: dict[str, subprocess.Popen] = {}
    try:
        for name, arguments in builds.items():
            cache = root / "build" / "pyinstaller-cache" / name
            cache.mkdir(parents=True, exist_ok=True)
            environment = {**os.environ, "PYINSTALLER_CONFIG_DIR": str(cache)}
            processes[name] = subprocess.Popen(arguments, cwd=root, env=environment)
    except BaseException:
        for process in processes.values():
            process.kill()
            process.wait()
        raise
    failures = []
    for name, process in processes.items():
        returncode = process.wait()
        if returncode:
            failures.append(subprocess.CalledProcessError(returncode, builds[name]))
    if failures:
        raise failures[0]


def stage_runtime_payload(root: Path) -> tuple[Path, Path]:
    """Create clean allowlisted data trees instead of freezing live build residue."""

    stage = root / "build" / "nebula-core-stage"
    shutil.rmtree(stage, ignore_errors=True)
    migrations = stage / "migrations"
    frontend = stage / "ui"
    migrations.mkdir(parents=True)
    frontend.mkdir(parents=True)

    migration_source = root / "src" / "nebula" / "v3" / "migrations"
    for source in sorted(migration_source.rglob("*")):
        if source.is_file() and source.suffix in {".py", ".mako"}:
            destination = migrations / source.relative_to(migration_source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)

    frontend_source = root / "ui" / "dist"
    if not (frontend_source / "index.html").is_file():
        raise RuntimeError("build ui/ before freezing Nebula Core")
    for source in sorted(frontend_source.rglob("*")):
        if source.is_file() and not source.name.endswith((".js.map", ".css.map")):
            destination = frontend / source.relative_to(frontend_source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    return migrations, frontend


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    require_runtime_imports()
    version = check_versions(root)
    ensure_product_knowledge()
    migrations, frontend = stage_runtime_payload(root)
    license_file = root / "LICENSE.md"
    if not license_file.is_file():
        raise RuntimeError("LICENSE.md is required for a distributable Core")
    report_assets = root / "src" / "nebula" / "v3" / "report_assets"
    required_fonts = (
        "NotoSans-Regular.ttf",
        "NotoSans-Bold.ttf",
        "NotoSansMono-Regular.ttf",
        "NotoSansMono-Bold.ttf",
        "OFL.txt",
    )
    if any(not (report_assets / "fonts" / name).is_file() for name in required_fonts):
        raise RuntimeError("the bundled report fonts and OFL license are required")
    operator_help = root / "src" / "nebula" / "v3" / "operator_help.md"
    if not operator_help.is_file():
        raise RuntimeError("the bundled Nebula 3 operator-help corpus is required")
    product_knowledge = root / "src" / "nebula" / "v3" / "product_knowledge.sqlite3.b85"
    if not product_knowledge.is_file():
        raise RuntimeError("the bundled Nebula product knowledge index is required")
    diagnostic_guidance = root / "src" / "nebula" / "v3" / "diagnostic_guidance.json"
    if not diagnostic_guidance.is_file():
        raise RuntimeError("the bundled diagnostic guidance catalog is required")
    assistant_destinations = (
        root / "src" / "nebula" / "v3" / "assistant_destinations.json"
    )
    if not assistant_destinations.is_file():
        raise RuntimeError("the bundled assistant navigation catalog is required")
    kali_tool_inventory = root / "src" / "nebula" / "v3" / "kali_tool_inventory.py"
    if not kali_tool_inventory.is_file():
        raise RuntimeError("the Kali security-tool inventory helper is required")
    egress_helper = root / "src" / "nebula" / "v3" / "egress_helper.py"
    if not egress_helper.is_file():
        raise RuntimeError("the Kali policy egress helper is required")
    public_ip_update = root / "src" / "nebula" / "v3" / "public_ip_update.py"
    if not public_ip_update.is_file():
        raise RuntimeError("the Kali public-IP update helper is required")
    terminal_entrypoint = root / "src" / "nebula" / "v3" / "terminal_entrypoint.sh"
    if not terminal_entrypoint.is_file():
        raise RuntimeError("the Kali terminal entrypoint is required")
    # Harness connections run this as a script, so the shim never imports Core.
    gateway_shim = root / "src" / "nebula" / "v3" / "mcp_gateway.py"
    if not gateway_shim.is_file():
        raise RuntimeError("the harness MCP gateway shim is required")

    target = target_triple()
    metadata_root = root / "build" / "nebula-core-metadata"
    build_info = metadata_root / "BUILD_INFO.json"
    notices = metadata_root / "THIRD_PARTY_NOTICES.txt"
    identity = write_build_metadata(
        build_info, version=version, target=target, root=root
    )
    notice_count = generate_notices(
        root / "poetry.lock", notices, root=root, target=target
    )

    arguments = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name",
        "nebula-core",
        "--specpath",
        str(root / "build" / "pyinstaller"),
        "--paths",
        str(root / "src"),
        "--collect-submodules",
        "nebula.v3",
        "--collect-all",
        "regex",
        "--collect-data",
        "chromadb",
        "--collect-all",
        "playwright",
        # The dialect and psycopg implementation load dynamically. Include the
        # binary package's bundled libpq as well as the Python driver modules.
        "--collect-all",
        "psycopg",
        "--collect-all",
        "psycopg_binary",
        "--hidden-import",
        "sqlalchemy.dialects.postgresql.psycopg",
        "--hidden-import",
        "sqlalchemy.dialects.sqlite.aiosqlite",
        # These packages load Python modules and a native greenlet extension.
        # collect-all also copies their upstream test trees into installers.
        "--hidden-import",
        "aiosqlite",
        "--copy-metadata",
        "aiosqlite",
        "--hidden-import",
        "greenlet",
        "--copy-metadata",
        "greenlet",
        "--hidden-import",
        "chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2",
        "--hidden-import",
        "chromadb.telemetry.product.posthog",
        "--hidden-import",
        "chromadb.api.rust",
        "--hidden-import",
        "onnxruntime",
        "--hidden-import",
        "tokenizers",
        "--hidden-import",
        "tqdm",
        "--add-data",
        f"{migrations}:nebula/v3/migrations",
        "--add-data",
        f"{build_info}:nebula/v3",
        "--add-data",
        f"{frontend}:ui/dist",
        "--add-data",
        f"{license_file}:licenses",
        "--add-data",
        f"{notices}:licenses",
        "--add-data",
        f"{report_assets}:nebula/v3/report_assets",
        "--add-data",
        f"{operator_help}:nebula/v3",
        "--add-data",
        f"{product_knowledge}:nebula/v3",
        "--add-data",
        f"{diagnostic_guidance}:nebula/v3",
        "--add-data",
        f"{assistant_destinations}:nebula/v3",
        "--add-data",
        f"{root / 'src/nebula/v3/runtime-compatibility.json'}:nebula/v3",
        "--add-data",
        f"{kali_tool_inventory}:nebula/v3",
        "--add-data",
        f"{egress_helper}:nebula/v3",
        "--add-data",
        f"{public_ip_update}:nebula/v3",
        "--add-data",
        f"{terminal_entrypoint}:nebula/v3",
        "--add-data",
        f"{gateway_shim}:nebula/v3",
    ]
    # Exclusions are defense in depth for developer/QA environments that may
    # contain unrelated global packages. The post-build audit is authoritative.
    for module in FORBIDDEN_MODULES:
        arguments.extend(["--exclude-module", module])
    arguments.extend(
        macos_codesign_arguments(
            platform=sys.platform,
            distribution=identity["distribution_channel"],
            identity=os.getenv("APPLE_SIGNING_IDENTITY"),
        )
    )
    arguments.append(str(root / "scripts" / "nebula_core_entry.py"))
    # A onefile executable has an extraction parent and a separate Python PID.
    # Keep it only as the compatibility connector. Retained supervisors/workers
    # need onedir so Popen.pid is the actual process checked by the host.
    runtime_arguments = arguments.copy()
    runtime_arguments[runtime_arguments.index("--onefile")] = "--onedir"
    runtime_arguments[runtime_arguments.index("--name") + 1] = "nebula-runtime"
    runtime_arguments[-1:-1] = ["--contents-directory", "_internal"]
    # The two freezes share no work, spec or output path, so they run at once.
    run_pyinstaller_builds(
        {"nebula-core": arguments, "nebula-runtime": runtime_arguments}, root=root
    )

    suffix = ".exe" if sys.platform == "win32" else ""
    source = root / "dist" / f"nebula-core{suffix}"
    audit = inspect_pyinstaller_binary(source)
    runtime_directory = root / "dist" / "nebula-runtime"
    runtime_name = f"nebula-runtime{suffix}"
    runtime_executable = runtime_directory / runtime_name
    runtime_audit = inspect_pyinstaller_directory(runtime_directory, runtime_name)
    destination = (
        root / "ui" / "src-tauri" / "binaries" / f"nebula-core-{target}{suffix}"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    # The replaceable desktop carries a complete immutable runtime payload.
    # Core copies it into the private retained store before any process starts.
    from nebula.v3.runtime_bundle import build_frozen_bundle

    runtime_bundle = root / "ui" / "src-tauri" / "resources" / "nebula-runtime"
    if runtime_bundle.exists():
        for child in runtime_bundle.iterdir():
            if child.name == ".gitignore":
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    resources = {
        name: root / "ui" / "src-tauri" / "resources" / name
        for name in ("playwright-browsers", "notebook-runtime")
        if (root / "ui" / "src-tauri" / "resources" / name).is_dir()
    }
    proxy_resource = root / "build" / "nebula-core-stage" / "security-proxy"
    proxy_resource.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "security-proxy" / "addon.py", proxy_resource / "addon.py")
    resources["security-proxy"] = proxy_resource
    manifest, manifest_digest = build_frozen_bundle(
        runtime_executable,
        frontend,
        runtime_bundle,
        runtime_directory=runtime_directory,
        resources=resources,
    )
    print(
        json.dumps(
            {
                "artifact": str(destination),
                "audit": audit,
                "runtime_audit": runtime_audit,
                "runtime_artifact": str(runtime_directory),
                "build": identity,
                "third_party_distributions": notice_count,
                "runtime_bundle": str(runtime_bundle),
                "runtime_version": manifest.version,
                "manifest_sha256": manifest_digest,
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
