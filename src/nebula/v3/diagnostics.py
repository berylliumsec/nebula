"""Structured, privacy-preserving local diagnostics for Nebula 3.

This module is the canonical Core implementation of ``nebula.diagnostic/v1`` and owns only
diagnostic data.  Evidence, terminal output, prompts, documents, command text,
and application records must remain in their purpose-built stores.
"""

from __future__ import annotations

from .async_utils import async_done_callback
from .credential_placeholders import scrub_active

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import platform
import re
import stat
import sys
import threading
import time
import traceback
import warnings
import zipfile
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, TypeVar
from uuid import uuid4

from .diagnostic_sensitive import (
    SensitiveDetailExpired,
    SensitiveDetailUnavailable,
    SensitiveDiagnosticStore,
)
from .diagnostic_worker_logs import MAX_EXPORT_BYTES, WorkerLogFile, WorkerLogs
from .version import __version__, build_metadata

DIAGNOSTIC_SCHEMA = "nebula.diagnostic/v1"
SETTINGS_SCHEMA = "nebula.diagnostics-settings/v1"

LEVELS = ("debug", "info", "warning", "error", "critical")
LEVEL_VALUES = {
    "debug": 10,
    "info": 20,
    "warning": 30,
    "error": 40,
    "critical": 50,
}

FEATURE_FILES: dict[str, str] = {
    "desktop": "desktop.log",
    "interface": "interface.log",
    "api": "api.log",
    "setup": "setup.log",
    "storage": "storage.log",
    "projects": "projects.log",
    "terminal": "terminal.log",
    "terminal-audit": "terminal-audit.log",
    "workspace": "workspace.log",
    "notes": "notes.log",
    "capture": "capture.log",
    "providers": "providers.log",
    "chat": "chat.log",
    "knowledge": "knowledge.log",
    "harnesses": "harnesses.log",
    "butler": "butler.log",
    "missions": "missions.log",
    "runtime": "runtime.log",
    "debugger": "debugger.log",
    "sandbox": "sandbox.log",
    "executions": "executions.log",
    "findings": "findings.log",
    "evidence": "evidence.log",
    "reports": "reports.log",
    "diagnostics": "diagnostics.log",
}

DESKTOP_OWNED_FEATURES = frozenset({"desktop", "interface"})
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROTATIONS = 2
MAX_ROTATION_AGE = timedelta(days=14)
MAX_DIRECTORY_BYTES = 256 * 1024 * 1024
MAX_QUEUE_RECORDS = 4096
MAX_METADATA_DEPTH = 5
MAX_METADATA_ITEMS = 64
MAX_STRING_LENGTH = 2048
MAX_STACK_FRAMES = 32
# Errors retained in process for the viewer while the disk copy is the durable
# one. Sized for days of a flapping dependency without unbounded growth.
MAX_MEMORY_ERRORS = 2_000
WRITE_RECOVERY_PROBE_SECONDS = 5.0
ERROR_MIRROR_PREFIX = "NEBULA_DIAGNOSTIC_ERROR "

_EVENT_CODE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)+$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_OS_ERROR_CODE = re.compile(r"\[(?:Errno|WinError) -?\d+\]\s*")
# Absolute POSIX paths, drive-letter paths and UNC paths. The lookbehind keeps
# URL authorities (``https://host/x``) and relative paths (``src/app.py``).
_ABSOLUTE_PATH = re.compile(
    r"(?<![\w:/\\])(?:/[^\s'\"`:]+|[A-Za-z]:\\[^\s'\"`]+|\\\\[^\s'\"`]+)"
)
_DENIED_KEY = re.compile(
    r"(?:secret|credential|authorization|cookie|header|body|prompt|content|"
    r"source(?:_?code)?|command|argv|stdout|stderr|document(?:_?text)?|"
    r"terminal(?:_?bytes|_?output)?|evidence(?:_?bytes)?|private(?:_?key)?|"
    r"password|passwd|api(?:_?key)?|access(?:_?token)?|refresh(?:_?token)?|"
    r"filename|file_?path|path|query|sql|payload|selected(?:_?text)?)",
    re.IGNORECASE,
)

# Metadata is intentionally constrained.  Feature-specific data should be
# represented by opaque identifiers, enums, counters, fingerprints, and timing.
_ALLOWED_METADATA_KEYS = frozenset(
    {
        "action",
        "adapter",
        "attempt",
        "available",
        "backend",
        "batch_count",
        "byte_count",
        "capability",
        "category",
        "chunk_count",
        "code",
        "collection_count",
        "component",
        "connection_state",
        "count",
        "current_revision",
        "decision",
        "device_id",
        "digest",
        "direction",
        "disk_bytes",
        "dropped_count",
        "entity_count",
        "entity_id",
        "entity_type",
        "exit_code",
        "expected_revision",
        "feature",
        "finish_reasons",
        "fingerprint",
        "format",
        "health",
        "hook_id",
        "http_status",
        "image_digest",
        "installed",
        "item_count",
        "kind",
        "limit",
        "method",
        "mode",
        "model_id",
        "operation",
        "operator_id",
        "origin",
        "policy",
        "persistence",
        "port_class",
        "provider",
        "queue_depth",
        "reason_code",
        "record_count",
        "recovered_count",
        "result",
        "retry_count",
        "revision",
        "route",
        "runner",
        "sequence_end",
        "sequence_start",
        "size_class",
        "state",
        "status",
        "step",
        "stream_choices",
        "stream_frames",
        "target_fingerprint",
        "task_count",
        "timeout_seconds",
        "tool_id",
        "transport",
        "truncated",
        "validation",
        "vendor_request_id",
        "version",
        "warning_count",
    }
)

DiagnosticLevel = Literal["debug", "info", "warning", "error", "critical"]
T = TypeVar("T")

_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "nebula_diagnostic_request_id", default=None
)
_operation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "nebula_diagnostic_operation_id", default=None
)
_parent_operation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "nebula_diagnostic_parent_operation_id", default=None
)
_project_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "nebula_diagnostic_project_id", default=None
)
_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "nebula_diagnostic_run_id", default=None
)
_execution_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "nebula_diagnostic_execution_id", default=None
)
_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "nebula_diagnostic_session_id", default=None
)


class DiagnosticsError(RuntimeError):
    """A safe diagnostics configuration or I/O failure."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def new_request_id() -> str:
    return _new_id("req")


def new_operation_id() -> str:
    return _new_id("op")


def new_error_id() -> str:
    return _new_id("err")


def _safe_identifier(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if _ID.fullmatch(text) else None


def _safe_text(value: Any, *, limit: int = MAX_STRING_LENGTH) -> str:
    """Return bounded single-record text without altering its contents."""

    if not isinstance(value, str):
        value = str(value)
    value = value.replace("\x00", "�")
    if len(value) > limit:
        return value[: limit - 1] + "…"
    return value


def _scrub_operator_detail(value: str) -> str:
    """Keep an exception's own message but not what the OS added to it.

    ``operator_detail`` is exported unredacted. Exception text that wraps an
    OSError carries the errno and the absolute host path the OS was asked for,
    which the metadata denylist deliberately keeps out of records.
    """

    return _ABSOLUTE_PATH.sub("<path>", _OS_ERROR_CODE.sub("", value)).strip()


def scrub_host_paths(value: str) -> str:
    """Error text for a client: the exception's own words, minus what the OS added.

    The same reduction ``operator_detail`` gets before export, for messages that
    reach the UI directly (an unreadable workspace file names its host path).
    """

    return _scrub_operator_detail(value)


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # diagnostic-expected: no running loop means a synchronous caller.
        return False
    return True


def _safe_duration(value: float | int | None) -> float | None:
    if value is None:
        return None
    try:
        duration = float(value)
    except (TypeError, ValueError):
        # diagnostic-expected: invalid optional timing is omitted safely.
        return None
    if not (0 <= duration <= 86_400_000) or not duration == duration:
        return None
    if duration in (float("inf"), float("-inf")):
        return None
    return round(duration, 3)


def _sanitize_value(value: Any, *, depth: int) -> Any:
    if depth > MAX_METADATA_DEPTH:
        return "[MAX_DEPTH]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return str(value)
        return value
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, Mapping):
        return _sanitize_metadata(value, depth=depth + 1)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [
            _sanitize_value(item, depth=depth + 1)
            for item in list(value)[:MAX_METADATA_ITEMS]
        ]
    # Bytes and arbitrary objects are never coerced: repr/string methods may
    # expose payloads or credentials.
    return f"[{type(value).__name__}]"


def _sanitize_metadata(
    metadata: Mapping[str, Any] | None, *, depth: int = 0
) -> dict[str, Any]:
    if not metadata:
        return {}
    safe: dict[str, Any] = {}
    for raw_key, value in list(metadata.items())[:MAX_METADATA_ITEMS]:
        key = str(raw_key).lower().replace("-", "_")
        if _DENIED_KEY.search(key) or key not in _ALLOWED_METADATA_KEYS:
            continue
        safe[key] = _sanitize_value(value, depth=depth + 1)
    return safe


def sanitize_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Public metadata sanitizer used by all Core diagnostic ingress paths."""

    return _sanitize_metadata(metadata)


def _normalize_level(value: str) -> DiagnosticLevel:
    level = value.strip().lower()
    if level not in LEVEL_VALUES:
        raise ValueError(f"unsupported diagnostics level: {value}")
    return level  # type: ignore[return-value]


def _normalize_feature(value: str) -> str:
    feature = value.strip().lower().replace("_", "-")
    if feature not in FEATURE_FILES:
        raise ValueError(f"unsupported diagnostics feature: {value}")
    return feature


@dataclass(frozen=True)
class DiagnosticSettings:
    global_level: DiagnosticLevel = "error"
    feature_levels: dict[str, DiagnosticLevel] = field(default_factory=dict)
    sensitive_detail_capture: bool = False
    schema: str = SETTINGS_SCHEMA

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> DiagnosticSettings:
        if payload.get("schema") != SETTINGS_SCHEMA:
            raise ValueError("unsupported diagnostics settings schema")
        if set(payload) - {
            "schema",
            "global_level",
            "feature_levels",
            "sensitive_detail_capture",
        }:
            raise ValueError("diagnostics settings contain unsupported fields")
        global_level = _normalize_level(str(payload.get("global_level", "")))
        raw_features = payload.get("feature_levels", {})
        if not isinstance(raw_features, Mapping):
            raise ValueError("feature_levels must be an object")
        features: dict[str, DiagnosticLevel] = {}
        for feature, level in raw_features.items():
            features[_normalize_feature(str(feature))] = _normalize_level(str(level))
        sensitive_detail_capture = payload.get("sensitive_detail_capture", False)
        if not isinstance(sensitive_detail_capture, bool):
            raise ValueError("sensitive_detail_capture must be a boolean")
        return cls(
            global_level=global_level,
            feature_levels=features,
            sensitive_detail_capture=sensitive_detail_capture,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "global_level": self.global_level,
            "feature_levels": dict(sorted(self.feature_levels.items())),
            "sensitive_detail_capture": self.sensitive_detail_capture,
        }

    def effective_level(self, feature: str) -> DiagnosticLevel:
        return self.feature_levels.get(feature, self.global_level)


@dataclass
class _PendingRecord:
    record: dict[str, Any]
    line: bytes
    completed: threading.Event | None = None


class DiagnosticManager:
    """Secure JSON-lines writer, settings owner, reader, and exporter."""

    def __init__(
        self,
        data_dir: Path,
        *,
        log_dir: Path | None = None,
        settings_path: Path | None = None,
        desktop_parent: bool = False,
        level_override: str | None = None,
        feature_level_overrides: Mapping[str, str] | None = None,
        sensitive_detail_store: SensitiveDiagnosticStore | None = None,
        queue_capacity: int = MAX_QUEUE_RECORDS,
        watch_settings: bool = True,
        heartbeat_seconds: float | None = None,
    ) -> None:
        self.data_dir = data_dir.expanduser().resolve()
        self.log_dir = (log_dir or self.data_dir / "logs").expanduser().resolve()
        self.settings_path = (
            (settings_path or self.data_dir / "diagnostics-settings.json")
            .expanduser()
            .resolve()
        )
        # Project and API workers log beside the host's own folder. A worker's
        # own data directory has none of these.
        self.worker_logs = WorkerLogs(self.data_dir / "runtime" / "workers")
        self.desktop_parent = desktop_parent
        self.launch_id = _new_id("launch")
        self._settings = DiagnosticSettings()
        self._sensitive_detail_store_override = sensitive_detail_store
        self._sensitive_detail_store: SensitiveDiagnosticStore | None = None
        self._level_override = level_override or os.getenv("NEBULA_DIAGNOSTICS_LEVEL")
        self._feature_level_overrides = dict(feature_level_overrides or {})
        raw_feature_override = os.getenv("NEBULA_DIAGNOSTICS_FEATURE_LEVELS")
        if raw_feature_override and not self._feature_level_overrides:
            try:
                decoded = json.loads(raw_feature_override)
                if isinstance(decoded, dict):
                    self._feature_level_overrides = {
                        str(key): str(value) for key, value in decoded.items()
                    }
            except json.JSONDecodeError:
                # diagnostic-expected: recorded after secure sinks initialize.
                self._override_decode_failed = True
            else:
                self._override_decode_failed = False
        else:
            self._override_decode_failed = False
        self._queue_capacity = max(1, queue_capacity)
        self._queue: deque[_PendingRecord] = deque()
        self._in_flight = 0
        self._condition = threading.Condition()
        self._writer_lock = threading.RLock()
        self._sequence = 0
        self._stop = False
        self._closed = False
        self._degraded = False
        # Write failures are recoverable per sink. Keep the failed paths until
        # that exact destination accepts a complete later record; a successful
        # feature write must not hide a still-broken aggregate errors sink.
        self._failed_write_paths: set[Path] = set()
        self._next_write_recovery_probe = 0.0
        self._last_failure: dict[str, Any] | None = None
        # The in-process copy keeps errors readable while a sink is unavailable;
        # disk holds the durable copy, so it is bounded rather than unbounded.
        self._memory_errors: deque[dict[str, Any]] = deque(maxlen=MAX_MEMORY_ERRORS)
        self._dropped_count = 0
        # Queue-pressure notices an event-loop caller did not wait for.
        self._loop_notice_waits_skipped = 0
        # Unreadable log lines are counted per file so the viewer can report a
        # torn write once per launch instead of once per read.
        self._unreadable_lines: dict[str, int] = {}
        self._unreadable_reported: dict[str, int] = {}
        self._last_drop_notice = 0.0
        self._last_sink_failure_notice = 0.0
        self._last_rotation: str | None = None
        self._settings_stamp: tuple[int, int, int, int, int] | None = None
        self._settings_load_failed = False
        self._last_prune = 0.0
        self._writer_thread: threading.Thread | None = None
        self._watcher_thread: threading.Thread | None = None
        self._writer_restarts = 0
        self._health_monitor: Any = None
        try:
            self._application_version = build_metadata()["version"]
        except Exception:
            # diagnostic-expected: source builds use the module version until
            # the secure diagnostic sinks exist; frozen builds fail elsewhere.
            self._application_version = __version__

        try:
            self._initialize_paths()
        except OSError as exc:
            # A manager still starts in memory-only degraded mode so health and
            # recent-error APIs remain useful when its configured directory is
            # unavailable. Native supervision captures this bounded message.
            self._mark_degraded("Local diagnostics could not initialize.", exc)
            with contextlib.suppress(OSError):
                # diagnostic-expected: stderr is the final emergency sink.
                sys.stderr.write(
                    "NEBULA_DIAGNOSTICS_UNAVAILABLE initialization-failed "
                    f"{type(exc).__name__}\n"
                )
                sys.stderr.flush()
        self._settings = self._load_settings(record_failure=False)
        self._configure_sensitive_detail_store()
        self._start_writer()
        self._validate_overrides()
        if watch_settings:
            self._watcher_thread = threading.Thread(
                target=self._settings_watch_loop,
                name="nebula-diagnostics-settings",
                daemon=True,
            )
            self._watcher_thread.start()
        self.record(
            "info",
            "diagnostics",
            "diagnostics.initialized",
            "Local diagnostics initialized.",
            outcome="success",
            metadata={"mode": "desktop-child" if desktop_parent else "headless"},
        )
        if self._override_decode_failed:
            self.record(
                "error",
                "diagnostics",
                "diagnostics.environment_override_invalid",
                "A diagnostics environment override was invalid; safe defaults remain active.",
                outcome="failure",
                stage="configuration",
                retryable=False,
            )
        if self._settings_load_failed:
            self.record(
                "error",
                "diagnostics",
                "diagnostics.settings_invalid",
                "Diagnostics preferences were unreadable; Error logging is active.",
                outcome="fallback",
                stage="settings-load",
                retryable=True,
            )
        from .log_writer_health import start_log_writer_monitor

        self._health_monitor = start_log_writer_monitor(
            self, interval_seconds=heartbeat_seconds
        )

    def _start_writer(self) -> None:
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name="nebula-diagnostics-writer",
            daemon=True,
        )
        self._writer_thread.start()

    @property
    def health_monitor(self) -> Any:
        """The log-writer health monitor, or ``None`` when heartbeats are off."""

        return self._health_monitor

    def writer_alive(self) -> bool:
        thread = self._writer_thread
        return thread is not None and thread.is_alive()

    def ensure_writer(self) -> bool:
        """Restart a writer thread that died; True when a restart happened."""

        with self._condition:
            if self._stop or self.writer_alive():
                return False
            self._writer_restarts += 1
            self._start_writer()
            return True

    def failed_write_files(self) -> list[str]:
        """Names (never paths) of sinks whose last write failed."""

        with self._writer_lock:
            return sorted(path.name for path in self._failed_write_paths)

    def owned_log_files(self) -> list[Path]:
        owned = set(FEATURE_FILES)
        if self.desktop_parent:
            owned -= DESKTOP_OWNED_FEATURES
        files = [self.log_dir / FEATURE_FILES[feature] for feature in sorted(owned)]
        if not self.desktop_parent:
            files.append(self.log_dir / "errors.log")
        return files

    def recover_sinks(self) -> dict[str, Any]:
        """Reopen every failed or missing sink and clear a recovered degraded flag.

        Each record already opens its file afresh, so recovery means: restart a
        dead writer, recreate deleted log files, force the failed-path probe
        now instead of on its timer, and drop the sticky ``degraded`` state
        once every sink accepts a write again.
        """

        restarted = self.ensure_writer()
        recreated = 0
        with self._writer_lock:
            for path in self.owned_log_files():
                if not path.exists():
                    try:
                        self._append(path, b"\n")
                    except OSError as exc:
                        # diagnostic-expected: the path joins the failed set,
                        # which the health monitor reports and keeps probing.
                        self._failed_write_paths.add(path)
                        self._record_failure(
                            "A diagnostics log file could not be recreated.", exc
                        )
                    else:
                        recreated += 1
            self._probe_failed_write_paths(force=True)
            failed = sorted(path.name for path in self._failed_write_paths)
        cleared = False
        if not failed and self._degraded and os.access(self.log_dir, os.W_OK):
            self._degraded = False
            cleared = True
        return {
            "restarted_writer": restarted,
            "recreated_files": recreated,
            "failed_files": failed,
            "cleared_degraded": cleared,
        }

    @property
    def settings(self) -> DiagnosticSettings:
        return self._settings

    def _initialize_paths(self) -> None:
        for directory in (self.data_dir, self.log_dir, self.settings_path.parent):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                directory.chmod(0o700)
            except OSError as exc:
                self._mark_degraded("Unable to secure the diagnostics directory.", exc)

        owned_features = set(FEATURE_FILES)
        if self.desktop_parent:
            owned_features -= DESKTOP_OWNED_FEATURES
        for feature in sorted(owned_features):
            self._secure_touch(self.log_dir / FEATURE_FILES[feature])
        if not self.desktop_parent:
            self._secure_touch(self.log_dir / "errors.log")

        if not self.settings_path.exists():
            self._atomic_write_json(self.settings_path, DiagnosticSettings().as_dict())
        else:
            self._secure_permissions(self.settings_path)
        self._remember_settings_stamp()
        self._prune(force=True)

    def _configure_sensitive_detail_store(self) -> None:
        if self._sensitive_detail_store_override is not None:
            self._sensitive_detail_store = self._sensitive_detail_store_override
            return
        enabled = self._settings.sensitive_detail_capture
        if self._sensitive_detail_store is None:
            self._sensitive_detail_store = SensitiveDiagnosticStore(
                self.data_dir / "diagnostic-details",
                enabled=enabled,
                owner="core",
            )
            return
        # Session-memory detail lives only in the store instance: rebuilding
        # it on every preference save would drop every detail captured so far.
        self._sensitive_detail_store.set_enabled(enabled)

    def _secure_touch(self, path: Path) -> None:
        try:
            descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(descriptor)
            self._secure_permissions(path)
        except OSError as exc:
            self._mark_degraded("A diagnostics log file is unavailable.", exc)

    @staticmethod
    def _secure_permissions(path: Path) -> None:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode != 0o600:
            path.chmod(0o600)

    def _atomic_write_json(self, path: Path, payload: Mapping[str, Any]) -> None:
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            self._secure_permissions(path)
            directory_descriptor = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        finally:
            with contextlib.suppress(FileNotFoundError):
                # diagnostic-expected: os.replace consumes the temp on success.
                temporary.unlink()

    def _load_settings(self, *, record_failure: bool = True) -> DiagnosticSettings:
        try:
            payload = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("diagnostics settings must be an object")
            settings = DiagnosticSettings.from_mapping(payload)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            settings = DiagnosticSettings()
            self._settings_load_failed = True
            if record_failure:
                self.record(
                    "error",
                    "diagnostics",
                    "diagnostics.settings_invalid",
                    "Diagnostics preferences were unreadable; Error logging is active.",
                    outcome="fallback",
                    stage="settings-load",
                    retryable=True,
                    exception=exc,
                )
        else:
            self._settings_load_failed = False
        self._remember_settings_stamp()
        return settings

    @staticmethod
    def _file_stamp(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
        return (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        )

    def _remember_settings_stamp(self) -> None:
        try:
            self._settings_stamp = self._file_stamp(self.settings_path.stat())
        except OSError:
            # diagnostic-expected: the settings watcher records unavailability.
            self._settings_stamp = None

    def _validate_overrides(self) -> None:
        try:
            if self._level_override:
                self._level_override = _normalize_level(self._level_override)
            self._feature_level_overrides = {
                _normalize_feature(feature): _normalize_level(level)
                for feature, level in self._feature_level_overrides.items()
            }
        except ValueError as exc:
            self._level_override = None
            self._feature_level_overrides = {}
            self.record(
                "error",
                "diagnostics",
                "diagnostics.process_override_invalid",
                "A process-only logging override was invalid; saved preferences are active.",
                outcome="fallback",
                stage="configuration",
                retryable=False,
                exception=exc,
            )

    def effective_level(self, feature: str) -> DiagnosticLevel:
        normalized = _normalize_feature(feature)
        feature_override = self._feature_level_overrides.get(normalized)
        if feature_override:
            return _normalize_level(feature_override)
        if self._level_override:
            return _normalize_level(self._level_override)
        return self._settings.effective_level(normalized)

    def enabled(self, level: str, feature: str) -> bool:
        normalized_level = _normalize_level(level)
        return (
            LEVEL_VALUES[normalized_level]
            >= LEVEL_VALUES[self.effective_level(feature)]
        )

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def _exception_fields(
        self, exception: BaseException | None
    ) -> tuple[str | None, list[str], list[dict[str, Any]]]:
        if exception is None:
            return None, [], []
        chain: list[str] = []
        seen: set[int] = set()
        current: BaseException | None = exception
        while current is not None and id(current) not in seen and len(chain) < 8:
            seen.add(id(current))
            chain.append(type(current).__name__)
            current = current.__cause__ or current.__context__
        frames: list[dict[str, Any]] = []
        if exception.__traceback__ is not None:
            for frame in traceback.extract_tb(exception.__traceback__)[
                -MAX_STACK_FRAMES:
            ]:
                module = Path(frame.filename).stem
                frames.append(
                    {
                        "module": _safe_text(module, limit=128),
                        "function": _safe_text(frame.name, limit=128),
                        "line": frame.lineno,
                    }
                )
        return type(exception).__name__, chain, frames

    def _build_record(
        self,
        level: DiagnosticLevel,
        feature: str,
        event_code: str,
        message: str,
        *,
        source: str,
        error_id: str | None,
        request_id: str | None,
        operation_id: str | None,
        parent_operation_id: str | None,
        project_id: str | None,
        run_id: str | None,
        execution_id: str | None,
        session_id: str | None,
        outcome: str | None,
        stage: str | None,
        duration_ms: float | int | None,
        retryable: bool | None,
        safe_failure_cause: str | None,
        exception: BaseException | None,
        exception_type_override: str | None,
        stack_frames_override: Sequence[Mapping[str, Any]] | None,
        metadata: Mapping[str, Any] | None,
        reason_code: str | None,
        operator_detail: str | None,
        impact: str | None,
        remediation_id: str | None,
        sensitive_detail_available: bool | None,
        sensitive_detail_expires_at: str | None,
    ) -> dict[str, Any]:
        exception_type, exception_chain, stack_frames = self._exception_fields(
            exception
        )
        if exception is None and exception_type_override:
            exception_type = _safe_text(exception_type_override, limit=128)
        if exception is None and stack_frames_override:
            stack_frames = []
            for frame in list(stack_frames_override)[:MAX_STACK_FRAMES]:
                module = frame.get("module")
                function = frame.get("function")
                line = frame.get("line")
                if not isinstance(module, str) or not isinstance(function, str):
                    continue
                if not isinstance(line, int) or line < 0:
                    continue
                stack_frames.append(
                    {
                        "module": _safe_text(module, limit=128),
                        "function": _safe_text(function, limit=128),
                        "line": line,
                    }
                )
        record: dict[str, Any] = {
            "schema": DIAGNOSTIC_SCHEMA,
            "timestamp": _utc_now(),
            "sequence": self._next_sequence(),
            "level": level.upper(),
            "feature": feature,
            "source": _safe_text(source, limit=128),
            "event_code": event_code,
            "message": _safe_text(message),
            "application_version": self._application_version,
            "launch_id": self.launch_id,
        }
        optional: dict[str, Any] = {
            "request_id": _safe_identifier(request_id),
            "operation_id": _safe_identifier(operation_id),
            "parent_operation_id": _safe_identifier(parent_operation_id),
            "error_id": _safe_identifier(error_id),
            "project_id": _safe_identifier(project_id),
            "run_id": _safe_identifier(run_id),
            "execution_id": _safe_identifier(execution_id),
            "session_id": _safe_identifier(session_id),
            "outcome": _safe_text(outcome, limit=64) if outcome else None,
            "stage": _safe_text(stage, limit=128) if stage else None,
            "duration_ms": _safe_duration(duration_ms),
            "retryable": retryable,
            "safe_failure_cause": _safe_text(safe_failure_cause)
            if safe_failure_cause
            else None,
            "exception_type": exception_type,
            "exception_chain": exception_chain or None,
            "stack_frames": stack_frames or None,
            "reason_code": _safe_text(reason_code, limit=64) if reason_code else None,
            "operator_detail": _scrub_operator_detail(_safe_text(operator_detail))
            if operator_detail
            else None,
            "impact": _safe_text(impact) if impact else None,
            "remediation_id": _safe_text(remediation_id, limit=160)
            if remediation_id
            else None,
            "sensitive_detail_available": sensitive_detail_available,
            "sensitive_detail_expires_at": _safe_text(
                sensitive_detail_expires_at, limit=64
            )
            if sensitive_detail_expires_at
            else None,
        }
        record.update(
            {key: value for key, value in optional.items() if value is not None}
        )
        safe_metadata = sanitize_metadata(metadata)
        if safe_metadata:
            record["metadata"] = safe_metadata
        return record

    def record(
        self,
        level: str,
        feature: str,
        event_code: str,
        message: str,
        *,
        source: str = "core",
        error_id: str | None = None,
        request_id: str | None = None,
        operation_id: str | None = None,
        parent_operation_id: str | None = None,
        project_id: str | None = None,
        run_id: str | None = None,
        execution_id: str | None = None,
        session_id: str | None = None,
        outcome: str | None = None,
        stage: str | None = None,
        duration_ms: float | int | None = None,
        retryable: bool | None = None,
        safe_failure_cause: str | None = None,
        exception: BaseException | None = None,
        sensitive_detail: str | None = None,
        exception_type: str | None = None,
        stack_frames: Sequence[Mapping[str, Any]] | None = None,
        metadata: Mapping[str, Any] | None = None,
        reason_code: str | None = None,
        operator_detail: str | None = None,
        impact: str | None = None,
        remediation_id: str | None = None,
        force: bool = False,
    ) -> str | None:
        normalized_level = _normalize_level(level)
        normalized_feature = _normalize_feature(feature)
        if not _EVENT_CODE.fullmatch(event_code):
            raise ValueError("diagnostic event codes must be stable dotted identifiers")
        if normalized_level in {"error", "critical"}:
            error_id = _safe_identifier(error_id) or new_error_id()
        if not force and not self.enabled(normalized_level, normalized_feature):
            return error_id
        if normalized_level in {"warning", "error", "critical"}:
            from .diagnostic_guidance import guidance_for, reason_code_for

            status_code = None
            if isinstance(metadata, Mapping) and isinstance(
                metadata.get("http_status"), int
            ):
                status_code = int(metadata["http_status"])
            reason_code = reason_code_for(
                exception,
                feature=normalized_feature,
                event_code=event_code,
                status_code=status_code,
                supplied=reason_code,
            )
            guidance = guidance_for(
                normalized_feature,
                reason_code,
                operator_detail=operator_detail or safe_failure_cause,
                impact=impact,
                remediation_id=remediation_id,
            )
            operator_detail = guidance.cause
            impact = guidance.impact
            remediation_id = guidance.remediation_id
        sensitive_available: bool | None = None
        sensitive_expires: str | None = None
        if (
            error_id
            and (exception is not None or sensitive_detail is not None)
            and (
                normalized_level in {"error", "critical"}
                # A recovered deviation may name its own id to keep exact
                # evidence, such as the provider response it recovered from.
                or (normalized_level == "warning" and sensitive_detail is not None)
            )
            and self._sensitive_detail_store is not None
        ):
            detail = (
                sensitive_detail
                if sensitive_detail is not None
                else (
                    f"{type(exception).__name__}: {_safe_text(str(exception), limit=64 * 1024).strip()}"
                )
            )
            try:
                capture = self._sensitive_detail_store.capture(
                    error_id,
                    detail,
                    source=source,
                    application_version=self._application_version,
                )
            except Exception as exc:
                # Protected detail is strictly best effort. Its failure must not
                # prevent the validated incident or its emergency ID from being
                # recorded.
                self._mark_degraded(
                    "Protected diagnostic detail could not be captured.", exc
                )
                sensitive_available = False
            else:
                sensitive_available = capture.available
                sensitive_expires = capture.expires_at
        wait_for: threading.Event | None = None
        own_record = normalized_level in {"error", "critical"}
        with self._condition:
            record = self._build_record(
                normalized_level,
                normalized_feature,
                event_code,
                message,
                source=source,
                error_id=error_id,
                request_id=request_id or _request_id.get(),
                operation_id=operation_id or _operation_id.get(),
                parent_operation_id=parent_operation_id or _parent_operation_id.get(),
                project_id=project_id or _project_id.get(),
                run_id=run_id or _run_id.get(),
                execution_id=execution_id or _execution_id.get(),
                session_id=session_id or _session_id.get(),
                outcome=outcome,
                stage=stage,
                duration_ms=duration_ms,
                retryable=retryable,
                safe_failure_cause=safe_failure_cause,
                exception=exception,
                exception_type_override=exception_type,
                stack_frames_override=stack_frames,
                metadata=metadata,
                reason_code=reason_code,
                operator_detail=operator_detail,
                impact=impact,
                remediation_id=remediation_id,
                sensitive_detail_available=sensitive_available,
                sensitive_detail_expires_at=sensitive_expires,
            )
            line = (
                json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            pending = _PendingRecord(record=record, line=line)
            if normalized_level in {"error", "critical"}:
                wait_for = threading.Event()
                pending.completed = wait_for
                # ERROR/CRITICAL records are allowed beyond the lower-level
                # queue bound. They are never discarded or overwritten.
                self._queue.append(pending)
                self._condition.notify()
            else:
                if len(self._queue) >= self._queue_capacity:
                    self._dropped_count += 1
                    wait_for = self._enqueue_drop_notice_locked()
                else:
                    self._queue.append(pending)
                    self._condition.notify()
                    return error_id

        # The single writer preserves global sequence order. CRITICAL records
        # and synchronous queue-pressure notices wait for the durable
        # append/fsync. ERROR records wait as well unless the caller is on an
        # asyncio event loop: disk latency there would stall every request and
        # websocket for as long as the writer needs, so the writer thread
        # acknowledges those on its own and its sink handling reports failures.
        # A queue-pressure notice is never the caller's own record: whatever
        # the caller's level, an event-loop caller must not wait for it (the
        # queue is full precisely because the writer is slow), so the notice
        # is left to the writer and the skipped wait is counted.
        if (
            wait_for is not None
            and (normalized_level == "error" or not own_record)
            and _on_event_loop()
        ):
            if not own_record:
                with self._condition:
                    self._loop_notice_waits_skipped += 1
            return error_id
        if wait_for is not None and not wait_for.wait(timeout=10):
            self._mark_degraded(
                "The diagnostics writer did not acknowledge an error record.",
                TimeoutError("diagnostics writer acknowledgement timed out"),
            )
            with contextlib.suppress(OSError):
                # diagnostic-expected: stderr is the final emergency sink.
                sys.stderr.write("NEBULA_DIAGNOSTICS_UNAVAILABLE writer-timeout\n")
                sys.stderr.flush()
        return error_id

    def _enqueue_drop_notice_locked(self) -> threading.Event | None:
        now = time.monotonic()
        if now - self._last_drop_notice < 60:
            return None
        self._last_drop_notice = now
        error_id = new_error_id()
        record = self._build_record(
            "error",
            "diagnostics",
            "diagnostics.records_dropped",
            "Lower-level diagnostic records were dropped because the local queue was full.",
            source="core",
            error_id=error_id,
            request_id=_request_id.get(),
            operation_id=_operation_id.get(),
            parent_operation_id=_parent_operation_id.get(),
            project_id=None,
            run_id=None,
            execution_id=None,
            session_id=None,
            outcome="degraded",
            stage="queue",
            duration_ms=None,
            retryable=True,
            safe_failure_cause="The bounded diagnostics queue reached capacity.",
            exception=None,
            exception_type_override=None,
            stack_frames_override=None,
            metadata={"dropped_count": self._dropped_count},
            reason_code="storage_write_failed",
            operator_detail=None,
            impact=None,
            remediation_id=None,
            sensitive_detail_available=False,
            sensitive_detail_expires_at=None,
        )
        completed = threading.Event()
        pending = _PendingRecord(
            record=record,
            line=(
                json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode("utf-8"),
            completed=completed,
        )
        self._queue.append(pending)
        self._condition.notify()
        return completed

    def _writer_loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._stop, timeout=0.5)
                if self._stop and not self._queue:
                    return
                batch: list[_PendingRecord] = []
                while self._queue and len(batch) < 256:
                    batch.append(self._queue.popleft())
                self._in_flight += len(batch)
            if batch:
                with self._writer_lock:
                    for pending in batch:
                        try:
                            self._write_pending(pending)
                        except BaseException as exc:
                            # The writer itself must not disappear because an
                            # unexpected filesystem/runtime failure escaped the
                            # normal sink handling.
                            self._emergency_sink_failure(pending, exc)
                        finally:
                            if pending.completed is not None:
                                pending.completed.set()
                with self._condition:
                    self._in_flight -= len(batch)
                    self._condition.notify_all()
            with self._writer_lock:
                try:
                    self._probe_failed_write_paths()
                except BaseException as exc:
                    # A probe failure must not end the only writer thread.
                    self._mark_degraded(
                        "A diagnostics recovery probe failed unexpectedly.", exc
                    )

    def _write_pending(self, pending: _PendingRecord) -> None:
        feature = str(pending.record["feature"])
        path = self.log_dir / FEATURE_FILES[feature]
        attempted_path = path
        retained = False
        try:
            self._append(path, pending.line)
            self._failed_write_paths.discard(path)
            if pending.record["level"] in {"ERROR", "CRITICAL"}:
                if self.desktop_parent:
                    # Desktop validates this complete bounded frame and owns
                    # aggregate errors.log.  stderr is already supervised.
                    sys.stderr.write(
                        ERROR_MIRROR_PREFIX
                        + pending.line.decode("utf-8").rstrip()
                        + "\n"
                    )
                    sys.stderr.flush()
                else:
                    aggregate = self.log_dir / "errors.log"
                    attempted_path = aggregate
                    self._append(aggregate, pending.line)
                    self._failed_write_paths.discard(aggregate)
                # Retained once every sink accepted it; the emergency path
                # retains it instead when one did not.
                self._memory_errors.append(dict(pending.record))
                retained = True
            if time.monotonic() - self._last_prune > 300:
                self._prune()
        except OSError as exc:
            self._emergency_sink_failure(
                pending, exc, retained=retained, failed_path=attempted_path
            )

    def _emergency_sink_failure(
        self,
        pending: _PendingRecord,
        exception: BaseException,
        *,
        retained: bool = False,
        failed_path: Path | None = None,
    ) -> None:
        """Retain errors and report logger failure through the final safe sink."""

        if failed_path is None:
            self._mark_degraded(
                "Local diagnostics storage became unavailable.", exception
            )
        else:
            if not self._failed_write_paths:
                self._next_write_recovery_probe = (
                    time.monotonic() + WRITE_RECOVERY_PROBE_SECONDS
                )
            self._failed_write_paths.add(failed_path)
            self._record_failure(
                "Local diagnostics storage became unavailable.", exception
            )
        is_error = pending.record.get("level") in {"ERROR", "CRITICAL"}
        if is_error and not retained:
            self._memory_errors.append(dict(pending.record))
        try:
            encoded_pending = pending.line.decode("utf-8").rstrip()
        except UnicodeError:
            # diagnostic-expected: pending lines are rebuilt as safe JSON below.
            encoded_pending = ""
        with contextlib.suppress(OSError, ValueError):
            # diagnostic-expected: stderr is the final emergency sink.
            if is_error and self.desktop_parent and encoded_pending:
                sys.stderr.write(ERROR_MIRROR_PREFIX + encoded_pending + "\n")
            elif encoded_pending:
                sys.stderr.write(
                    "NEBULA_DIAGNOSTICS_UNAVAILABLE " + encoded_pending + "\n"
                )
            sys.stderr.flush()

        now = time.monotonic()
        if now - self._last_sink_failure_notice < 60:
            return
        self._last_sink_failure_notice = now
        with self._condition:
            failure = self._build_record(
                "critical",
                "diagnostics",
                "diagnostics.logging_unavailable",
                "The local diagnostics sink is unavailable.",
                source="core",
                error_id=new_error_id(),
                request_id=_request_id.get(),
                operation_id=_operation_id.get(),
                parent_operation_id=_parent_operation_id.get(),
                project_id=None,
                run_id=None,
                execution_id=None,
                session_id=None,
                outcome="degraded",
                stage="write",
                duration_ms=None,
                retryable=True,
                safe_failure_cause="A required diagnostics file could not be written.",
                exception=exception,
                exception_type_override=None,
                stack_frames_override=None,
                metadata={"component": "writer"},
                reason_code="storage_write_failed",
                operator_detail=None,
                impact=None,
                remediation_id=None,
                sensitive_detail_available=False,
                sensitive_detail_expires_at=None,
            )
        self._memory_errors.append(failure)
        encoded_failure = json.dumps(failure, sort_keys=True, separators=(",", ":"))
        with contextlib.suppress(OSError, ValueError):
            # diagnostic-expected: stderr is the final emergency sink.
            prefix = (
                ERROR_MIRROR_PREFIX
                if self.desktop_parent
                else "NEBULA_DIAGNOSTICS_UNAVAILABLE "
            )
            sys.stderr.write(prefix + encoded_failure + "\n")
            sys.stderr.flush()

    def _probe_failed_write_paths(self, *, force: bool = False) -> None:
        """Recheck failed sinks without waiting for another matching record."""

        if not self._failed_write_paths:
            return
        now = time.monotonic()
        if not force and now < self._next_write_recovery_probe:
            return
        self._next_write_recovery_probe = now + WRITE_RECOVERY_PROBE_SECONDS
        for path in tuple(self._failed_write_paths):
            try:
                # Readers explicitly ignore blank lines. Writing one byte proves
                # that the destination, quota, and rotation path are usable
                # again without manufacturing a diagnostic incident.
                self._append(path, b"\n")
            except OSError as exc:
                # diagnostic-expected: the failed recovery probe stays degraded
                # and retains the concrete sink failure for health reporting.
                self._record_failure(
                    "Local diagnostics storage remains unavailable.", exc
                )
            else:
                self._failed_write_paths.discard(path)

    def _append(self, path: Path, line: bytes) -> None:
        self._rotate_if_needed(path, len(line))
        descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            written = 0
            while written < len(line):
                try:
                    written += os.write(descriptor, line[written:])
                except OSError:
                    # A partially written record must not swallow the next one:
                    # close the torn line so only the fragment is unreadable.
                    if written and not line[:written].endswith(b"\n"):
                        with contextlib.suppress(OSError):
                            # diagnostic-expected: the raised failure is reported
                            # by the caller's sink-failure path.
                            os.write(descriptor, b"\n")
                    raise
            if b'"level":"ERROR"' in line or b'"level":"CRITICAL"' in line:
                os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _rotate_if_needed(self, path: Path, incoming_bytes: int) -> None:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            # diagnostic-expected: first write creates the pre-secured file.
            self._secure_touch(path)
            size = 0
        if size + incoming_bytes <= MAX_FILE_BYTES:
            return
        oldest = path.with_name(f"{path.name}.{MAX_ROTATIONS}")
        with contextlib.suppress(FileNotFoundError):
            # diagnostic-expected: the oldest rotation is optional.
            oldest.unlink()
        for index in range(MAX_ROTATIONS - 1, 0, -1):
            source = path.with_name(f"{path.name}.{index}")
            target = path.with_name(f"{path.name}.{index + 1}")
            if source.exists():
                os.replace(source, target)
        if path.exists():
            os.replace(path, path.with_name(f"{path.name}.1"))
        self._secure_touch(path)
        self._last_rotation = _utc_now()

    def _prune(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_prune < 300:
            return
        self._last_prune = now
        cutoff = datetime.now(UTC) - MAX_ROTATION_AGE
        rotations = [
            path
            for path in self.log_dir.glob("*.log.*")
            if path.is_file() and path.name.rsplit(".", 1)[-1].isdigit()
        ]
        for path in rotations:
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                if modified < cutoff:
                    path.unlink()
            except OSError as exc:
                self._mark_degraded(
                    "An expired diagnostics rotation could not be removed.", exc
                )

        files = [path for path in self.log_dir.iterdir() if path.is_file()]
        total = sum(path.stat().st_size for path in files)
        if total <= MAX_DIRECTORY_BYTES:
            return
        removable = sorted(
            (path for path in files if re.search(r"\.log\.\d+$", path.name)),
            key=lambda item: item.stat().st_mtime,
        )
        for path in removable:
            if total <= MAX_DIRECTORY_BYTES:
                break
            try:
                size = path.stat().st_size
                path.unlink()
                total -= size
            except OSError as exc:
                self._mark_degraded(
                    "The diagnostics directory cap could not be enforced.", exc
                )

    def _mark_degraded(self, message: str, exception: BaseException) -> None:
        self._degraded = True
        self._record_failure(message, exception)

    def _record_failure(self, message: str, exception: BaseException) -> None:
        self._last_failure = {
            "timestamp": _utc_now(),
            "message": message,
            "exception_type": type(exception).__name__,
        }

    def _settings_watch_loop(self) -> None:
        while not self._stop:
            with self._condition:
                self._condition.wait(timeout=0.5)
                if self._stop:
                    return
            try:
                stamp = self._file_stamp(self.settings_path.stat())
            except OSError as exc:
                if self._settings_stamp is not None:
                    self._settings_stamp = None
                    self.record(
                        "error",
                        "diagnostics",
                        "diagnostics.settings_unavailable",
                        "Diagnostics preferences became unavailable; Error logging is active.",
                        outcome="fallback",
                        stage="settings-reload",
                        retryable=True,
                        exception=exc,
                    )
                    self._settings = DiagnosticSettings()
                    self._configure_sensitive_detail_store()
                continue
            if stamp == self._settings_stamp:
                continue
            self._settings = self._load_settings()
            # The desktop shell writes this file directly, so a capture
            # preference changed there has to reach the store as well.
            self._configure_sensitive_detail_store()
            self.record(
                "info",
                "diagnostics",
                "diagnostics.settings_reloaded",
                "Diagnostics preferences were reloaded.",
                outcome="success",
                stage="settings-reload",
            )

    def update_settings(self, payload: Mapping[str, Any]) -> DiagnosticSettings:
        settings = DiagnosticSettings.from_mapping(payload)
        try:
            self._atomic_write_json(self.settings_path, settings.as_dict())
        except OSError as exc:
            error_id = self.record(
                "error",
                "diagnostics",
                "diagnostics.settings_write_failed",
                "Diagnostics preferences could not be saved.",
                outcome="failure",
                stage="settings-write",
                retryable=True,
                exception=exc,
            )
            raise DiagnosticsError(
                f"diagnostics preferences could not be saved ({error_id})"
            ) from exc
        self._settings = settings
        self._configure_sensitive_detail_store()
        self._remember_settings_stamp()
        self.record(
            "info",
            "diagnostics",
            "diagnostics.settings_updated",
            "Diagnostics preferences were updated.",
            outcome="success",
            stage="settings-write",
            metadata={"count": len(settings.feature_levels)},
        )
        return settings

    def reset_settings(self) -> DiagnosticSettings:
        return self.update_settings(DiagnosticSettings().as_dict())

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            with self._condition:
                if not self._queue and self._in_flight == 0:
                    return True
                self._condition.notify()
            time.sleep(0.01)
        return False

    def close(self) -> None:
        if self._closed:
            return
        if self._health_monitor is not None:
            self._health_monitor.stop()
        self.record(
            "info",
            "diagnostics",
            "diagnostics.stopping",
            "Local diagnostics are stopping.",
            outcome="success",
        )
        self.flush()
        with self._condition:
            self._stop = True
            self._condition.notify_all()
        if self._writer_thread:
            self._writer_thread.join(timeout=5)
        if self._watcher_thread:
            self._watcher_thread.join(timeout=2)
        self._closed = True

    def _disk_usage(self) -> int:
        try:
            return sum(
                path.stat().st_size for path in self.log_dir.iterdir() if path.is_file()
            )
        except OSError as exc:
            self._mark_degraded("Diagnostics disk usage could not be measured.", exc)
            return 0

    @property
    def degraded(self) -> bool:
        """Whether failure records may be lost.

        Takes no writer lock, so a stalled log write cannot delay a health poll.
        """

        return (
            self._degraded
            or bool(self._failed_write_paths)
            or not os.access(self.log_dir, os.W_OK)
        )

    def status(self) -> dict[str, Any]:
        degraded = self.degraded
        return {
            "schema": "nebula.diagnostics-status/v1",
            "writable": not degraded,
            "degraded": degraded,
            # Absolute log/settings paths stay out of this payload: /health and
            # /diagnostics/files answer cookie-paired devices, and the paths
            # reveal the operator's account name and home layout.
            "global_level": self._settings.global_level,
            "feature_levels": dict(sorted(self._settings.feature_levels.items())),
            "effective_levels": {
                feature: self.effective_level(feature) for feature in FEATURE_FILES
            },
            "process_override": self._level_override,
            "disk_usage_bytes": self._disk_usage(),
            "last_rotation": self._last_rotation,
            "dropped_record_count": self._dropped_count,
            "loop_notice_waits_skipped": self._loop_notice_waits_skipped,
            "unreadable_record_count": sum(self._unreadable_lines.values()),
            "queued_record_count": len(self._queue) + self._in_flight,
            "last_failure": self._last_failure,
            "sensitive_detail_capture": self._settings.sensitive_detail_capture,
            "sensitive_detail_persistence": (
                self._sensitive_detail_store.persistence
                if self._sensitive_detail_store is not None
                else "disabled"
            ),
        }

    def list_files(self) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        for path in sorted(self.log_dir.glob("*.log*")):
            if not path.is_file() or path.is_symlink():
                continue
            info = path.stat()
            files.append(
                {
                    "name": path.name,
                    "size_bytes": info.st_size,
                    "modified_at": datetime.fromtimestamp(info.st_mtime, UTC)
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z"),
                }
            )
        for item in self.worker_logs.files()[0]:
            files.append(
                {
                    "name": item.label,
                    "worker": item.worker,
                    "size_bytes": item.size,
                    "modified_at": datetime.fromtimestamp(item.modified, UTC)
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z"),
                }
            )
        return files

    def _read_log_records(self, path: Path) -> list[dict[str, Any]]:
        """Return the JSON records held by one diagnostic log file.

        Blank lines and lines that are not a single JSON object are skipped, so
        one torn write cannot make the surrounding records unreadable.  Skipped
        lines are counted per file and reported once per launch rather than once
        per read: a report is itself a record, and an error-level report lands in
        the aggregate the reader just read, so reporting per read turned a single
        corrupt line into a new error on every viewer refresh.
        """

        records: list[dict[str, Any]] = []
        skipped = 0
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    # diagnostic-expected: skipped lines are counted here and
                    # reported by _report_unreadable_lines.
                    skipped += 1
                    continue
                if isinstance(payload, dict):
                    records.append(payload)
                else:
                    skipped += 1
        self._unreadable_lines[path.name] = skipped
        return records

    def _report_unreadable_lines(
        self, name: str, *, event_code: str, stage: str
    ) -> None:
        skipped = self._unreadable_lines.get(name, 0)
        if skipped <= self._unreadable_reported.get(name, 0):
            return
        self._unreadable_reported[name] = skipped
        self.record(
            "error",
            "diagnostics",
            event_code,
            "Unreadable lines in a local diagnostic log were skipped.",
            outcome="degraded",
            stage=stage,
            retryable=False,
            reason_code="integrity_failed",
            operator_detail=(
                "A local diagnostic log holds lines that are not valid "
                "diagnostic JSON, which a failed or torn write leaves behind."
            ),
            impact=(
                "The unreadable lines were skipped. Every other record in the "
                "file was read normally."
            ),
            metadata={"component": name, "count": skipped},
        )

    def recent_errors(
        self,
        *,
        feature: str | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        normalized_feature = _normalize_feature(feature) if feature else None

        def matches(item: Mapping[str, Any]) -> bool:
            return (
                not normalized_feature or item.get("feature") == normalized_feature
            ) and (not after or str(item.get("timestamp", "")) > after)

        return self._matching_errors(matches, after=after, limit=limit)

    def _worker_errors(
        self,
        matches: Callable[[Mapping[str, Any]], bool],
        *,
        after: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Recent failures from worker folders, sanitized and naming their worker."""

        names: list[str] = []

        def failed(file: WorkerLogFile, error: OSError) -> None:
            self.record(
                "error",
                "diagnostics",
                "diagnostics.viewer_read_failed",
                "Recent diagnostic errors could not be read.",
                outcome="failure",
                stage="viewer-read",
                retryable=True,
                exception=error,
                metadata={"component": file.label},
            )

        def unreadable(file: WorkerLogFile, count: int) -> None:
            names.append(file.label)
            self._unreadable_lines[file.label] = count

        found = self.worker_logs.errors(
            limit=limit,
            after=after,
            matches=matches,
            failed=failed,
            unreadable=unreadable,
        )
        for name in names:
            self._report_unreadable_lines(
                name,
                event_code="diagnostics.viewer_record_invalid",
                stage="viewer-read",
            )
            if not self._unreadable_lines.get(name):
                self._unreadable_lines.pop(name, None)
        records: list[dict[str, Any]] = []
        for file, item in found:
            record = self._sanitize_export_record(item)
            if not isinstance(record.get("sequence"), int):
                record["sequence"] = 0
            record["worker"] = file.worker
            if record.get("sensitive_detail_available") is True:
                # Detail a worker holds only in its memory cannot be shown here.
                record["sensitive_detail_available"] = self.worker_logs.has_detail(
                    file.worker, record.get("error_id")
                )
            records.append(record)
        return records

    def _matching_errors(
        self,
        matches: Callable[[Mapping[str, Any]], bool],
        *,
        after: str | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        bounded_limit = min(max(limit, 1), 500)
        # Errors recorded on an event loop are acknowledged asynchronously, so
        # give the writer a bounded moment to land them before reading.
        self.flush(timeout=1.0)
        records: list[dict[str, Any]] = []
        paths: list[Path]
        if self.desktop_parent:
            # Core cannot read the desktop-owned aggregate. Its in-memory copy
            # still makes the API useful if the native command is unavailable.
            paths = []
        else:
            aggregate = self.log_dir / "errors.log"
            paths = [
                aggregate.with_name(f"{aggregate.name}.{index}")
                for index in range(MAX_ROTATIONS, 0, -1)
            ] + [aggregate]
        for path in paths:
            try:
                records.extend(self._read_log_records(path))
            except FileNotFoundError:
                # diagnostic-expected: a retained rotation need not exist.
                self._unreadable_lines.pop(path.name, None)
                continue
            except OSError as exc:
                self.record(
                    "error",
                    "diagnostics",
                    "diagnostics.viewer_read_failed",
                    "Recent diagnostic errors could not be read.",
                    outcome="failure",
                    stage="viewer-read",
                    retryable=True,
                    exception=exc,
                )
                break
        for path in paths:
            self._report_unreadable_lines(
                path.name,
                event_code="diagnostics.viewer_record_invalid",
                stage="viewer-read",
            )
        with self._writer_lock:
            records.extend(
                dict(item)
                for item in self._memory_errors
                if item.get("level") in {"ERROR", "CRITICAL"}
            )
        records = [item for item in records if matches(item)]
        records.extend(self._worker_errors(matches, after=after, limit=bounded_limit))
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in records:
            key = ":".join(
                str(item.get(name, ""))
                for name in (
                    "source",
                    "launch_id",
                    "sequence",
                    "event_code",
                    "error_id",
                )
            )
            if not key.strip(":"):
                key = json.dumps(item, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        unique.sort(
            key=lambda item: (
                str(item.get("timestamp", "")),
                int(item.get("sequence", 0)),
            )
        )
        return unique[-bounded_limit:]

    def export(
        self, output: Path, *, performance_snapshot: dict[str, Any] | None = None
    ) -> Path:
        output = output.expanduser().resolve()
        if output.suffix.lower() != ".zip":
            raise ValueError("diagnostics export must use a .zip extension")
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Bundles are read by support; drain asynchronously acknowledged errors
        # so the bundle includes everything recorded before the export began.
        self.flush(timeout=2.0)
        temporary = output.with_name(f".{output.name}.{uuid4().hex}.tmp")
        manifest: dict[str, str] = {}

        def source_failed(exc: BaseException) -> None:
            self.record(
                "error",
                "diagnostics",
                "diagnostics.export_source_failed",
                "A diagnostics file could not be included in the export.",
                outcome="degraded",
                stage="export-read",
                retryable=True,
                exception=exc,
                metadata={"count": 1},
            )

        try:
            with zipfile.ZipFile(
                temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
            ) as archive:
                for path in sorted(self.log_dir.iterdir()):
                    if not path.is_file() or path.is_symlink():
                        continue
                    if not re.fullmatch(r"[A-Za-z0-9-]+\.log(?:\.[12])?", path.name):
                        continue
                    if path.name.startswith("nebula-core-startup.log"):
                        try:
                            data = self._encode_emergency_log(
                                path.read_text(encoding="utf-8", errors="replace")
                            )
                        except OSError as exc:
                            # diagnostic-expected: recorded by source_failed; the bundle continues.
                            source_failed(exc)
                            continue
                        name = f"logs/{path.name}"
                        archive.writestr(name, data)
                        manifest[name] = hashlib.sha256(data).hexdigest()
                        continue
                    sanitized_lines: list[str] = []
                    try:
                        for payload in self._read_log_records(path):
                            sanitized = self._sanitize_export_record(payload)
                            sanitized_lines.append(
                                json.dumps(
                                    sanitized, sort_keys=True, separators=(",", ":")
                                )
                            )
                    except (OSError, UnicodeError) as exc:
                        # diagnostic-expected: recorded by source_failed; the bundle continues.
                        source_failed(exc)
                        continue
                    self._report_unreadable_lines(
                        path.name,
                        event_code="diagnostics.export_record_invalid",
                        stage="export-validation",
                    )
                    data = (
                        "\n".join(sanitized_lines) + ("\n" if sanitized_lines else "")
                    ).encode("utf-8")
                    name = f"logs/{path.name}"
                    archive.writestr(name, data)
                    manifest[name] = hashlib.sha256(data).hexdigest()

                worker_files, omitted_workers = self.worker_logs.files()
                worker_bytes = omitted_files = 0
                for item in worker_files:
                    if worker_bytes >= MAX_EXPORT_BYTES:
                        omitted_files += 1
                        continue
                    try:
                        records, skipped, used = self.worker_logs.read(
                            item, maximum=MAX_FILE_BYTES
                        )
                    except OSError as exc:
                        # diagnostic-expected: recorded by source_failed; the bundle continues.
                        source_failed(exc)
                        continue
                    worker_bytes += used
                    self._unreadable_lines[item.label] = skipped
                    self._report_unreadable_lines(
                        item.label,
                        event_code="diagnostics.export_record_invalid",
                        stage="export-validation",
                    )
                    data = "".join(
                        json.dumps(
                            self._sanitize_export_record(record),
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        + "\n"
                        for record in records
                    ).encode("utf-8")
                    name = f"logs/{item.label}"
                    archive.writestr(name, data)
                    manifest[name] = hashlib.sha256(data).hexdigest()

                if performance_snapshot is not None:
                    performance_bytes = json.dumps(
                        performance_snapshot, sort_keys=True, separators=(",", ":")
                    ).encode("utf-8")
                    archive.writestr("performance.json", performance_bytes)
                    manifest["performance.json"] = hashlib.sha256(
                        performance_bytes
                    ).hexdigest()

                export_health = dict(self.status())
                export_health.pop("log_directory", None)
                export_health.pop("settings_path", None)
                metadata = {
                    "schema": "nebula.diagnostics-export/v1",
                    "created_at": _utc_now(),
                    "build": build_metadata(),
                    "platform": {
                        "system": platform.system(),
                        "release": platform.release(),
                        "machine": platform.machine(),
                        "python": platform.python_version(),
                    },
                    "settings": self._settings.as_dict(),
                    "health": export_health,
                    # Bounded to the most recently failing workers.
                    "worker_logs": {
                        "omitted_workers": omitted_workers,
                        "omitted_files": omitted_files,
                    },
                }
                metadata_bytes = json.dumps(
                    metadata, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                archive.writestr("metadata.json", metadata_bytes)
                manifest["metadata.json"] = hashlib.sha256(metadata_bytes).hexdigest()
                manifest_bytes = json.dumps(
                    {"schema": "nebula.diagnostics-manifest/v1", "sha256": manifest},
                    sort_keys=True,
                    indent=2,
                ).encode("utf-8")
                archive.writestr("SHA256SUMS.json", manifest_bytes)
            os.chmod(temporary, 0o600)
            os.replace(temporary, output)
            os.chmod(output, 0o600)
        except Exception as exc:
            with contextlib.suppress(FileNotFoundError):
                # diagnostic-expected: creation can fail before the temp exists.
                temporary.unlink()
            self.record(
                "error",
                "diagnostics",
                "diagnostics.export_failed",
                "The local diagnostics export could not be generated.",
                outcome="failure",
                stage="export",
                retryable=True,
                exception=exc,
            )
            raise
        self.record(
            "info",
            "diagnostics",
            "diagnostics.export_completed",
            "A local diagnostics export was generated.",
            outcome="success",
            stage="export",
            metadata={"count": len(manifest)},
        )
        return output

    @staticmethod
    def _sanitize_export_record(payload: Mapping[str, Any]) -> dict[str, Any]:
        allowed = {
            "schema",
            "timestamp",
            "sequence",
            "level",
            "feature",
            "source",
            "event_code",
            "message",
            "application_version",
            "launch_id",
            "request_id",
            "operation_id",
            "parent_operation_id",
            "error_id",
            "project_id",
            "run_id",
            "execution_id",
            "session_id",
            "outcome",
            "stage",
            "duration_ms",
            "retryable",
            "safe_failure_cause",
            "reason_code",
            "operator_detail",
            "impact",
            "remediation_id",
            "sensitive_detail_available",
            "sensitive_detail_expires_at",
            "exception_type",
            "exception_chain",
            "stack_frames",
            "metadata",
        }
        result: dict[str, Any] = {}
        for key, value in payload.items():
            if key not in allowed:
                continue
            if key == "metadata" and isinstance(value, Mapping):
                result[key] = sanitize_metadata(value)
            else:
                result[key] = DiagnosticManager._sanitize_export_value(value, depth=0)
        return result

    def resolve_incidents(
        self, records: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        from .diagnostic_guidance import resolve_incidents

        return [
            incident.model_dump(mode="json", by_alias=True)
            for incident in resolve_incidents(records)
        ]

    def incident(self, error_id: str) -> dict[str, Any] | None:
        matching = self._matching_errors(
            lambda record: (
                error_id
                in (
                    record.get("error_id"),
                    record.get("request_id"),
                    record.get("operation_id"),
                    record.get("parent_operation_id"),
                )
            ),
            limit=500,
        )
        if not matching:
            return None
        incidents = self.resolve_incidents(matching)
        return incidents[0] if incidents else None

    def reveal_sensitive_detail(
        self,
        error_id: str,
        *,
        operator_id: str,
        action: Literal["reveal", "copy"],
    ) -> str:
        if self._sensitive_detail_store is None:
            raise SensitiveDetailUnavailable("sensitive detail capture is unavailable")
        try:
            detail = self._sensitive_detail_store.reveal(error_id)
        except SensitiveDetailExpired:
            raise
        except SensitiveDetailUnavailable:
            # diagnostic-expected: a worker's failure keeps its detail in that
            # worker's own folder.
            roots = self.worker_logs.detail_roots(error_id)
            if not roots:
                raise
            detail = self._sensitive_detail_store.reveal(error_id, root=roots[0])
        self.record(
            "info",
            "diagnostics",
            "diagnostics.sensitive_detail.accessed",
            "An operator accessed protected diagnostic detail.",
            outcome="success",
            stage="sensitive-detail",
            metadata={"operator_id": operator_id, "action": action},
            force=True,
        )
        return detail

    @staticmethod
    def _encode_emergency_log(value: str) -> bytes:
        """Include the bounded emergency startup log verbatim."""

        return value.encode("utf-8", errors="replace")

    @staticmethod
    def _sanitize_export_value(value: Any, *, depth: int) -> Any:
        if depth > MAX_METADATA_DEPTH:
            return "[MAX_DEPTH]"
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            return _safe_text(value)
        if isinstance(value, Mapping):
            return {
                _safe_text(
                    str(key), limit=64
                ): DiagnosticManager._sanitize_export_value(item, depth=depth + 1)
                for key, item in list(value.items())[:MAX_METADATA_ITEMS]
                if not _DENIED_KEY.search(str(key))
            }
        if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
            return [
                DiagnosticManager._sanitize_export_value(item, depth=depth + 1)
                for item in list(value)[:MAX_METADATA_ITEMS]
            ]
        return f"[{type(value).__name__}]"


_manager_lock = threading.RLock()
_manager: DiagnosticManager | None = None
_hooks_lock = threading.Lock()
_hooks_installed = False


def configure_diagnostics(
    data_dir: Path,
    *,
    log_dir: Path | None = None,
    settings_path: Path | None = None,
    desktop_parent: bool | None = None,
    level_override: str | None = None,
    feature_level_overrides: Mapping[str, str] | None = None,
    watch_settings: bool = True,
) -> DiagnosticManager:
    """Configure the process-global manager, closing any prior instance."""

    global _manager
    if log_dir is None and os.getenv("NEBULA_V3_LOG_DIR"):
        log_dir = Path(os.environ["NEBULA_V3_LOG_DIR"])
    if settings_path is None and os.getenv("NEBULA_V3_DIAGNOSTICS_SETTINGS"):
        settings_path = Path(os.environ["NEBULA_V3_DIAGNOSTICS_SETTINGS"])
    if desktop_parent is None:
        desktop_parent = os.getenv("NEBULA_V3_DIAGNOSTICS_PARENT", "").lower() in {
            "1",
            "true",
            "desktop",
        }
    with _manager_lock:
        if _manager is not None:
            _manager.close()
        _manager = DiagnosticManager(
            data_dir,
            log_dir=log_dir,
            settings_path=settings_path,
            desktop_parent=desktop_parent,
            level_override=level_override,
            feature_level_overrides=feature_level_overrides,
            watch_settings=watch_settings,
        )
        return _manager


def get_diagnostics() -> DiagnosticManager | None:
    return _manager


def require_diagnostics() -> DiagnosticManager:
    if _manager is None:
        raise DiagnosticsError("local diagnostics are not initialized")
    return _manager


def shutdown_diagnostics() -> None:
    """Flush, close, and clear the process-global diagnostics owner."""

    global _manager
    with _manager_lock:
        manager = _manager
        _manager = None
    if manager is not None:
        manager.close()


def record_diagnostic(
    level: str,
    feature: str,
    event_code: str,
    message: str,
    **fields: Any,
) -> str | None:
    manager = get_diagnostics()
    if manager is None:
        return None
    return manager.record(level, feature, event_code, message, **fields)


def diagnostic_error_id(exception: BaseException) -> str | None:
    """Return an error identifier already attached anywhere in an exception chain."""

    seen: set[int] = set()
    current: BaseException | None = exception
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        candidate = getattr(current, "_nebula_diagnostic_error_id", None)
        if isinstance(candidate, str) and _ID.fullmatch(candidate):
            return candidate
        current = current.__cause__ or current.__context__
    return None


def diagnostic_error_feature(exception: BaseException) -> str | None:
    """Return the feature that first recorded an exception-chain failure."""

    seen: set[int] = set()
    current: BaseException | None = exception
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        candidate = getattr(current, "_nebula_diagnostic_feature", None)
        if isinstance(candidate, str) and candidate in FEATURE_FILES:
            return candidate
        current = current.__cause__ or current.__context__
    return None


def _attach_error_id(
    exception: BaseException, error_id: str | None, feature: str | None = None
) -> None:
    if error_id is None:
        return
    with contextlib.suppress(Exception):
        # diagnostic-expected: some built-in exception instances are immutable.
        setattr(exception, "_nebula_diagnostic_error_id", error_id)
        if feature in FEATURE_FILES:
            setattr(exception, "_nebula_diagnostic_feature", feature)


def _repeats_as_writer(exception: BaseException) -> bool:
    """Whether a read-only attempt refused this and Core runs it again."""

    from .execution_scope import is_retried_read_only_refusal

    return is_retried_read_only_refusal(exception)


def record_caught_exception(
    feature: str,
    event_code: str,
    message: str,
    exception: BaseException,
    *,
    stage: str,
    metadata: Mapping[str, Any] | None = None,
    sensitive_detail: str | None = None,
    operation_failed: bool = False,
) -> str | None:
    """Classify a reviewed catch site without recording exception messages.

    Validation/fallback conditions are warnings, cancellation is expected
    control flow at Debug, and other caught exceptions are operation failures.
    Callers still decide whether to recover, persist a failed state, or rethrow.
    A caller that stops operator work because of the exception passes
    ``operation_failed``: a validation-class cause is then still an operation
    failure at Error, so the default level keeps it.
    """

    name = type(exception).__name__
    lowered_name = name.lower()
    status_code = getattr(exception, "status_code", None)
    if not isinstance(status_code, int):
        status_code = None
    if isinstance(exception, (asyncio.CancelledError, GeneratorExit)) or any(
        marker in lowered_name
        for marker in ("disconnect", "stopasynciteration", "endofstream")
    ):
        level = "debug"
        outcome = "disconnected" if "disconnect" in lowered_name else "cancelled"
        retryable = False
        safe_cause = "The operation ended through expected control flow."
    elif _repeats_as_writer(exception):
        level = "debug"
        outcome = "retrying"
        retryable = True
        safe_cause = "The read also writes; Core repeats it with write access."
    elif status_code is not None and status_code < 500:
        level = "warning"
        outcome = "denied"
        retryable = status_code in {408, 409, 425, 429}
        safe_cause = "The operation was rejected safely."
    elif isinstance(
        exception,
        (
            ValueError,
            LookupError,
            UnicodeError,
            TimeoutError,
        ),
    ) or any(
        marker in lowered_name
        for marker in (
            "conflict",
            "validation",
            "invalid",
            "notfound",
            "not_found",
            "policy",
            "privacy",
            "denied",
            "capacity",
            "configuration",
            "unsupported",
            "stateerror",
            "state_error",
        )
    ):
        level = "warning"
        outcome = "fallback"
        retryable = isinstance(exception, TimeoutError)
        if isinstance(exception, TimeoutError):
            safe_cause = "The operation exceeded its bounded time limit."
        elif "conflict" in lowered_name:
            safe_cause = "The saved revision changed before the operation completed."
        elif "notfound" in lowered_name or "not_found" in lowered_name:
            safe_cause = "A required local entity or resource was not found."
        elif any(marker in lowered_name for marker in ("policy", "privacy", "denied")):
            safe_cause = "A safety or privacy policy denied the operation."
        else:
            safe_cause = "The operation encountered recoverable invalid or stale input."
    else:
        level = (
            "critical"
            if any(
                marker in lowered_name for marker in ("integrity", "securityinvariant")
            )
            else "error"
        )
        outcome = "failure"
        retryable = isinstance(exception, OSError)
        if isinstance(exception, PermissionError):
            safe_cause = (
                "The operating system denied access to a required local resource."
            )
        elif isinstance(exception, OSError):
            safe_cause = "A required local operating-system operation failed."
        elif "integrity" in lowered_name:
            safe_cause = "A required integrity verification failed."
        elif "provider" in lowered_name:
            safe_cause = (
                "The configured model provider could not complete the operation."
            )
        else:
            safe_cause = f"The operation raised {name}."
        existing = diagnostic_error_id(exception)
        if existing is not None:
            return existing
    if operation_failed and level == "warning":
        existing = diagnostic_error_id(exception)
        if existing is not None:
            return existing
        level = "error"
        outcome = "failure"
    stable_code = getattr(exception, "code", None)
    stable_metadata: dict[str, Any] = dict(metadata or {})
    if isinstance(stable_code, str) and re.fullmatch(
        r"[a-z][a-z0-9._-]{1,159}", stable_code
    ):
        stable_metadata["code"] = stable_code
    metadata = stable_metadata if stable_metadata else None
    from .diagnostic_guidance import reason_code_for

    reason_code = reason_code_for(
        exception,
        feature=feature,
        event_code=event_code,
        status_code=status_code,
    )
    if reason_code in {
        "transport_closed",
        "dependency_unavailable",
        "timeout",
        "rate_limited",
        "storage_write_failed",
        "stale_state",
    }:
        retryable = True
    operator_detail: str | None = None
    exception_module = type(exception).__module__
    if exception_module.startswith("nebula."):
        detail = scrub_active(_safe_text(str(exception))).strip()
        if detail:
            operator_detail = detail
    emergency_error_id = new_error_id() if level in {"error", "critical"} else None
    recorded_error_id = record_diagnostic(
        level,
        feature,
        event_code,
        message,
        error_id=emergency_error_id,
        outcome=outcome,
        stage=stage,
        retryable=retryable,
        safe_failure_cause=safe_cause,
        reason_code=reason_code,
        operator_detail=operator_detail,
        exception=exception,
        sensitive_detail=sensitive_detail,
        metadata=metadata,
    )
    error_id = recorded_error_id or emergency_error_id
    if level in {"error", "critical"}:
        _attach_error_id(exception, error_id, feature)
    return error_id


@contextlib.contextmanager
def diagnostic_context(
    *,
    request_id: str | None = None,
    operation_id: str | None = None,
    parent_operation_id: str | None = None,
    project_id: str | None = None,
    run_id: str | None = None,
    execution_id: str | None = None,
    session_id: str | None = None,
) -> Iterator[None]:
    values = (
        (_request_id, request_id),
        (_operation_id, operation_id),
        (_parent_operation_id, parent_operation_id),
        (_project_id, project_id),
        (_run_id, run_id),
        (_execution_id, execution_id),
        (_session_id, session_id),
    )
    tokens: list[
        tuple[contextvars.ContextVar[str | None], contextvars.Token[str | None]]
    ] = []
    try:
        for variable, value in values:
            if value is not None:
                tokens.append((variable, variable.set(_safe_identifier(value))))
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


@contextlib.contextmanager
def diagnostic_operation(
    feature: str,
    event_prefix: str,
    message: str,
    *,
    operation_id: str | None = None,
    parent_operation_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> Iterator[str]:
    operation = operation_id or new_operation_id()
    parent = parent_operation_id or _operation_id.get()
    started = time.monotonic()
    with diagnostic_context(operation_id=operation, parent_operation_id=parent):
        record_diagnostic(
            "info",
            feature,
            f"{event_prefix}.started",
            message,
            outcome="started",
            metadata=metadata,
        )
        try:
            yield operation
        except BaseException as exc:
            error_id = record_diagnostic(
                "error",
                feature,
                f"{event_prefix}.failed",
                f"{message} failed.",
                outcome="failure",
                duration_ms=(time.monotonic() - started) * 1000,
                retryable=False,
                exception=exc,
                metadata=metadata,
            )
            _attach_error_id(exc, error_id, feature)
            raise
        else:
            record_diagnostic(
                "info",
                feature,
                f"{event_prefix}.completed",
                f"{message} completed.",
                outcome="success",
                duration_ms=(time.monotonic() - started) * 1000,
                metadata=metadata,
            )


def current_request_id() -> str | None:
    return _request_id.get()


def current_operation_id() -> str | None:
    return _operation_id.get()


def create_diagnostic_task(
    coroutine: Any,
    *,
    feature: str,
    event_code: str,
    failure_message: str,
    durable_failure: Callable[[BaseException], Any] | None = None,
    name: str | None = None,
) -> asyncio.Task[Any]:
    """Create a correlated task whose unhandled failure is never silent."""

    parent = current_operation_id()
    child = new_operation_id()

    task_context = contextvars.copy_context()
    task_context.run(_operation_id.set, child)
    task_context.run(_parent_operation_id.set, parent)
    # Passing the original coroutine directly avoids leaking it when a newly
    # created task is cancelled before its first scheduling opportunity.
    task = asyncio.create_task(coroutine, name=name, context=task_context)

    def completed(done: asyncio.Task[Any]) -> None:
        if done.cancelled():
            record_diagnostic(
                "debug",
                feature,
                f"{event_code}.cancelled",
                "A background operation was cancelled.",
                outcome="cancelled",
                operation_id=child,
                parent_operation_id=parent,
            )
            return
        try:
            exception = done.exception()
        except asyncio.CancelledError:
            record_diagnostic(
                "debug",
                feature,
                f"{event_code}.cancelled",
                "A background operation completed through cancellation.",
                outcome="cancelled",
                operation_id=child,
                parent_operation_id=parent,
            )
            return
        if exception is None:
            return
        if diagnostic_error_id(exception) is None:
            error_id = record_diagnostic(
                "error",
                feature,
                f"{event_code}.failed",
                failure_message,
                outcome="failure",
                retryable=False,
                exception=exception,
                operation_id=child,
                parent_operation_id=parent,
            )
            _attach_error_id(exception, error_id, feature)
        if durable_failure is not None:
            try:
                result = durable_failure(exception)
                if asyncio.iscoroutine(result):
                    create_diagnostic_task(
                        result,
                        feature=feature,
                        event_code=f"{event_code}.durable_state",
                        failure_message=(
                            "A failed background operation could not persist its "
                            "terminal state."
                        ),
                        name=(f"{name}-durable-state" if name else None),
                    )
            except Exception as callback_error:
                record_diagnostic(
                    "error",
                    feature,
                    f"{event_code}.durable_state_failed",
                    "A failed background operation could not persist its terminal state.",
                    outcome="failure",
                    stage="durable-state",
                    retryable=True,
                    exception=callback_error,
                    operation_id=child,
                    parent_operation_id=parent,
                )

    task.add_done_callback(async_done_callback(completed), context=task_context)
    return task


async def gather_diagnostic(
    *awaitables: Awaitable[Any],
    feature: str,
    event_code: str,
    failure_message: str,
    stage: str,
) -> list[Any]:
    """Drain several operations and classify every returned exception."""

    results = list(await asyncio.gather(*awaitables, return_exceptions=True))
    for result in results:
        if isinstance(result, BaseException):
            record_caught_exception(
                feature,
                event_code,
                failure_message,
                result,
                stage=stage,
            )
    return results


def install_exception_hooks() -> None:
    """Install process, thread, and asyncio hooks without swallowing failures."""

    global _hooks_installed
    with _hooks_lock:
        if _hooks_installed:
            return
        _hooks_installed = True

    previous_sys_hook = sys.excepthook

    def system_hook(
        exception_type: type[BaseException],
        exception: BaseException,
        trace: TracebackType | None,
    ) -> None:
        del exception_type, trace
        record_diagnostic(
            "critical",
            "diagnostics",
            "diagnostics.process_unhandled_exception",
            "Nebula Core stopped because of an unhandled exception.",
            outcome="failure",
            stage="process",
            retryable=False,
            exception=exception,
        )
        previous_sys_hook(type(exception), exception, exception.__traceback__)

    sys.excepthook = system_hook

    previous_thread_hook = threading.excepthook

    def thread_hook(arguments: threading.ExceptHookArgs) -> None:
        record_diagnostic(
            "critical",
            "diagnostics",
            "diagnostics.thread_unhandled_exception",
            "A Nebula Core thread stopped because of an unhandled exception.",
            outcome="failure",
            stage="thread",
            retryable=False,
            exception=arguments.exc_value,
            metadata={
                "component": arguments.thread.name if arguments.thread else "thread"
            },
        )
        previous_thread_hook(arguments)

    threading.excepthook = thread_hook
    _install_warning_hook()

    with contextlib.suppress(RuntimeError):
        # diagnostic-expected: synchronous startup may not yet own an event loop.
        install_asyncio_exception_hook()


def _install_warning_hook() -> None:
    """Route Python/third-party warnings without retaining their message or path."""

    if getattr(warnings.showwarning, "_nebula_diagnostics_hook", False):
        return

    def warning_hook(
        message: Warning | str,
        category: type[Warning],
        filename: str,
        lineno: int,
        file: Any = None,
        line: str | None = None,
    ) -> None:
        del message, filename, lineno, file, line
        record_diagnostic(
            "warning",
            "diagnostics",
            "diagnostics.runtime.warning",
            "A Python runtime or dependency warning was emitted.",
            outcome="degraded",
            stage="runtime-warning",
            retryable=False,
            metadata={"category": category.__name__},
        )

    setattr(warning_hook, "_nebula_diagnostics_hook", True)
    warnings.showwarning = warning_hook
    _install_logging_adapter()


class _SanitizingDiagnosticHandler(logging.Handler):
    """Translate dependency log warnings without formatting their payload."""

    _nebula_diagnostics_handler = True

    def emit(self, record: logging.LogRecord) -> None:
        level: DiagnosticLevel = (
            "error" if record.levelno >= logging.ERROR else "warning"
        )
        exception = (
            record.exc_info[1]
            if record.exc_info is not None
            and isinstance(record.exc_info[1], BaseException)
            else None
        )
        record_diagnostic(
            level,
            "diagnostics",
            f"diagnostics.runtime.log_{level}",
            "A Python dependency emitted a runtime diagnostic.",
            outcome="failure" if level == "error" else "degraded",
            stage="dependency-logging",
            retryable=False,
            exception=exception,
            metadata={"category": record.levelname},
        )


def _install_logging_adapter() -> None:
    root = logging.getLogger()
    if any(
        getattr(handler, "_nebula_diagnostics_handler", False)
        for handler in root.handlers
    ):
        return
    root.addHandler(_SanitizingDiagnosticHandler(level=logging.WARNING))


def install_asyncio_exception_hook() -> None:
    """Install the sanitizing handler on the currently running event loop."""

    loop = asyncio.get_running_loop()
    if getattr(loop, "_nebula_diagnostics_hook_installed", False):
        return
    previous_asyncio_hook = loop.get_exception_handler()

    def asyncio_hook(
        event_loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        exception = context.get("exception")
        if not isinstance(exception, BaseException):
            exception = RuntimeError("unhandled asyncio operation")
        error_id = record_diagnostic(
            "error",
            "diagnostics",
            "diagnostics.asyncio_unhandled_exception",
            "An asynchronous Core operation failed without a handler.",
            outcome="failure",
            stage="asyncio",
            retryable=False,
            exception=exception,
        )
        _attach_error_id(exception, error_id, "diagnostics")
        if previous_asyncio_hook:
            previous_asyncio_hook(event_loop, context)
        else:
            event_loop.default_exception_handler(context)

    loop.set_exception_handler(asyncio_hook)
    setattr(loop, "_nebula_diagnostics_hook_installed", True)


__all__ = [
    "DESKTOP_OWNED_FEATURES",
    "DIAGNOSTIC_SCHEMA",
    "ERROR_MIRROR_PREFIX",
    "FEATURE_FILES",
    "LEVELS",
    "SETTINGS_SCHEMA",
    "DiagnosticManager",
    "DiagnosticSettings",
    "DiagnosticsError",
    "configure_diagnostics",
    "create_diagnostic_task",
    "current_operation_id",
    "current_request_id",
    "diagnostic_error_feature",
    "diagnostic_error_id",
    "diagnostic_context",
    "diagnostic_operation",
    "gather_diagnostic",
    "get_diagnostics",
    "install_asyncio_exception_hook",
    "install_exception_hooks",
    "new_error_id",
    "new_operation_id",
    "new_request_id",
    "record_diagnostic",
    "record_caught_exception",
    "require_diagnostics",
    "sanitize_metadata",
    "scrub_host_paths",
    "shutdown_diagnostics",
]
