"""Best-effort memory watchdog (``nebula.memory-runner/v1``) for macOS SSH hosts.

macOS has no cgroups, so this is **not** kernel containment. It is a watchdog
that runs as the SSH login user and speaks the same client protocol as the
Linux root runner (:mod:`nebula.v3.host_memory_runner`): ``info``, ``create``,
``observe``, ``update``, ``remove`` and ``spawn``, one JSON request on stdin,
a refusal line on stderr and exit status 125.

How it bounds a command:

* Each command starts as ``/bin/sh -c`` in a new session. The supervisor tracks
  its process tree: every process whose parent is tracked, or whose session or
  process group is the command's, joins the job. A tracked process stays
  tracked after its parent exits (reparenting to launchd), because the job
  remembers each process by PID and start time.
* About every 0.25 s it sums the tracked processes' ``phys_footprint``
  (``proc_pid_rusage``; resident size when that is unreadable). Compressed and
  swapped memory count in that footprint, so they count against the limit.
  Above ``max_bytes`` it kills every tracked process and reports a
  ``memory_limit_exceeded`` kill in ``oom_kill_count``.
* ``remove`` kills the tracked tree and verifies that none of it is left.
  Processes a finished command left running keep the job populated until they
  exit.

Known limits (also in ``docs/MEMORY_BUDGETS.md``): memory allocated between two
samples is seen late; a process that detaches into a new session and whose
parent exits within one sample interval is not seen; processes run as the
login user, so they can signal or inspect each other and the supervisor; and a
setuid child's memory is unreadable.

The supervisor is not a launchd agent. The client mode starts it on first use,
detached in its own session, so commands keep the same macOS privacy (TCC)
context a plain SSH command gets. It keeps job state on disk, so ``observe``
and ``remove`` work from any later SSH connection and after a restart, and it
exits after an idle period with no jobs.

Stdlib only; must run under ``/usr/bin/python3 -I`` (Python 3.9 on a stock Mac
with the Command Line Tools).
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

PROTOCOL = "nebula.memory-runner/v1"
ENFORCEMENT = "watchdog"
MAX_REQUEST_BYTES = 256 * 1024
MAX_JOB_BYTES = 1 << 50
MIN_JOB_BYTES = 16 * 1024 * 1024
JOB_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
SIGNALS = {"TERM": signal.SIGTERM, "KILL": signal.SIGKILL, "INT": signal.SIGINT}
SAMPLE_SECONDS = 0.25
KILL_VERIFY_SECONDS = 15.0
IDLE_EXIT_SECONDS = 15 * 60.0
SOCKET_NAME = "runner.sock"
CLIENT_MARKER = "nebula-memory-runner-refused:"
CLIENT_REFUSED = 125
CLIENT_OPERATIONS = {"info", "create", "observe", "update", "remove", "spawn"}
CLIENT_DRAIN_SECONDS = 2.0
START_WAIT_SECONDS = 10.0


class RunnerError(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


def group_name(job_id: str) -> str:
    # Core names every job group by this 64-hex identity (host_group_id).
    return hashlib.sha256(job_id.encode()).hexdigest()


# -- process table through libproc ---------------------------------------------

PROC_ALL_PIDS = 1
PROC_PIDTBSDINFO = 3
PROC_BSDINFO_SIZE = 136
RUSAGE_INFO_V0 = 0
SZOMB = 5
# struct proc_bsdinfo offsets
_STATUS, _PPID, _UID, _RUID, _PGID = 4, 16, 20, 28, 100
_START_SEC, _START_USEC = 120, 128
CTL_KERN, KERN_ARGMAX, KERN_PROCARGS2 = 1, 8, 49
# Every command and its descendants inherit this variable; the watchdog finds
# a descendant that detached into a new session by it (see ``Job.marker``).
JOB_MARKER = "NEBULA_MEMORY_JOB"
# struct rusage_info_v0 offsets
_RESIDENT, _FOOTPRINT = 64, 72


class Proc:
    __slots__ = ("pid", "ppid", "pgid", "uid", "ruid", "start", "zombie")

    def __init__(self, pid, ppid, pgid, uid, ruid, start, zombie):
        self.pid, self.ppid, self.pgid = pid, ppid, pgid
        self.uid, self.ruid = uid, ruid
        self.start, self.zombie = start, zombie


class ProcessTable:
    """Reads every process's parent, group and start time, and its footprint."""

    def __init__(self) -> None:
        self.lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        self.lib.proc_listpids.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        self.lib.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        self.lib.proc_pid_rusage.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        self._info = ctypes.create_string_buffer(PROC_BSDINFO_SIZE)
        self._usage = ctypes.create_string_buffer(512)
        self._arguments: Optional[ctypes.Array] = None

    def pids(self) -> List[int]:
        size = self.lib.proc_listpids(PROC_ALL_PIDS, 0, None, 0)
        if size <= 0:
            raise RunnerError("failed", "the process list could not be read")
        # Room for processes started since the size was read.
        buffer = (ctypes.c_int * (size // 4 + 256))()
        used = self.lib.proc_listpids(PROC_ALL_PIDS, 0, buffer, ctypes.sizeof(buffer))
        return [pid for pid in buffer[: max(0, used) // 4] if pid > 0]

    def read(self, pid: int) -> Optional[Proc]:
        got = self.lib.proc_pidinfo(
            pid, PROC_PIDTBSDINFO, 0, self._info, PROC_BSDINFO_SIZE
        )
        if got != PROC_BSDINFO_SIZE:
            return None
        raw = self._info.raw
        status, ppid, uid, ruid, pgid = (
            struct.unpack_from("<I", raw, offset)[0]
            for offset in (_STATUS, _PPID, _UID, _RUID, _PGID)
        )
        seconds, micros = struct.unpack_from("<QQ", raw, _START_SEC)
        return Proc(
            pid, ppid, pgid, uid, ruid, seconds * 1_000_000 + micros, status == SZOMB
        )

    def scan(self) -> Dict[int, Proc]:
        table: Dict[int, Proc] = {}
        for pid in self.pids():
            proc = self.read(pid)
            if proc is not None:
                table[pid] = proc
        return table

    def _sysctl(self, names: List[int], buffer, size: int) -> int:
        mib = (ctypes.c_int * len(names))(*names)
        length = ctypes.c_size_t(size)
        if self.lib.sysctl(mib, len(names), buffer, ctypes.byref(length), None, 0):
            return -1
        return int(length.value)

    def environment(self, pid: int) -> bytes:
        """The process's argv and environment from its last exec ('' if unreadable)."""

        if self._arguments is None:
            value = ctypes.c_int(0)
            if self._sysctl([CTL_KERN, KERN_ARGMAX], ctypes.byref(value), 4) < 0:
                return b""
            self._arguments = ctypes.create_string_buffer(max(value.value, 4096))
        used = self._sysctl(
            [CTL_KERN, KERN_PROCARGS2, pid],
            self._arguments,
            ctypes.sizeof(self._arguments),
        )
        return self._arguments.raw[: max(0, used)]

    def footprint(self, pid: int) -> Optional[int]:
        if self.lib.proc_pid_rusage(pid, RUSAGE_INFO_V0, self._usage) != 0:
            return None
        resident, footprint = struct.unpack_from("<QQ", self._usage.raw, _RESIDENT)
        return footprint or resident

    @staticmethod
    def capacity() -> int:
        value = ctypes.c_uint64(0)
        size = ctypes.c_size_t(ctypes.sizeof(value))
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        if lib.sysctlbyname(
            b"hw.memsize", ctypes.byref(value), ctypes.byref(size), None, 0
        ):
            raise RunnerError("unsupported", "hw.memsize could not be read")
        return int(value.value)


def _session(pid: int) -> Optional[int]:
    try:
        return os.getsid(pid)
    except OSError:
        # diagnostic-expected: an exited process has no session to report.
        return None


# -- jobs ------------------------------------------------------------------------


class Job:
    def __init__(self, job_id: str, limits: Tuple[int, int]):
        self.job_id, self.group = job_id, group_name(job_id)
        self.max_bytes, self.swap_bytes = limits
        # pid -> start time (microseconds) of every live tracked process.
        self.tracked: Dict[int, int] = {}
        # The session/process group the command was started in (its first pid).
        self.leaders: List[int] = []
        # Leaders whose session or group held a process of this job in this
        # supervisor's last pass. Never saved: after a restart or a reboot the
        # number may name someone else's group, so it is proved again first.
        self.confirmed: Set[int] = set()
        self.current = 0
        self.peak = 0
        self.kills = 0
        self.unreadable = 0
        self.processes: Dict[int, subprocess.Popen] = {}

    @property
    def marker(self) -> bytes:
        return f"\0{JOB_MARKER}={self.group}\0".encode()

    def document(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "max_bytes": self.max_bytes,
            "swap_bytes": self.swap_bytes,
            "tracked": {str(pid): start for pid, start in self.tracked.items()},
            "leaders": self.leaders,
            "peak": self.peak,
            "kills": self.kills,
        }

    @classmethod
    def load(cls, document: Dict[str, Any]) -> "Job":
        job = cls(document["job_id"], (document["max_bytes"], document["swap_bytes"]))
        job.tracked = {
            int(pid): int(start) for pid, start in document["tracked"].items()
        }
        job.leaders = [int(pid) for pid in document.get("leaders", [])]
        job.peak, job.kills = (
            int(document.get("peak", 0)),
            int(document.get("kills", 0)),
        )
        return job

    def report(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "group_id": self.group,
            "enforcement": ENFORCEMENT,
            "max_bytes": self.max_bytes,
            "swap_bytes": self.swap_bytes,
            "high_bytes": None,
            "current_bytes": self.current,
            "peak_bytes": self.peak,
            # Watchdog kills for exceeding max_bytes. The name matches the
            # kernel runner's report so Core settles it as a memory-limit kill.
            "oom_kill_count": self.kills,
            "watchdog_kill_count": self.kills,
            "populated": bool(self.tracked),
            "process_count": len(self.tracked),
            "unreadable_process_count": self.unreadable,
        }


class Watchdog:
    def __init__(self, state: Path, table: Optional[ProcessTable] = None):
        self.state = state
        self.jobs_dir = state / "jobs"
        self.table = table or ProcessTable()
        self.lock = threading.RLock()
        self.jobs: Dict[str, Job] = {}
        self.authority = ""
        self.capacity = 0
        self.active = 0
        self.last_activity = time.monotonic()
        # (pid, start) -> job group named by the process's exec environment,
        # or "" when it has none. Read once per process.
        self.marks: Dict[Tuple[int, int], str] = {}

    # -- setup -------------------------------------------------------------
    def prepare(self) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state, 0o700)
        instance_path = self.state / "instance"
        if not instance_path.exists():
            temporary = self.state / ".instance.tmp"
            temporary.write_text(uuid.uuid4().hex, encoding="ascii")
            os.replace(temporary, instance_path)
        instance = instance_path.read_text(encoding="ascii").strip()
        # Stable across supervisor restarts and reboots: job files under this
        # state directory are the record of what the watchdog still tracks.
        self.authority = hashlib.sha256(
            f"{instance}\0{self.state}".encode()
        ).hexdigest()
        self.capacity = self.table.capacity()
        for path in sorted(self.jobs_dir.glob("*.json")):
            try:
                job = Job.load(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError, TypeError):
                # diagnostic-expected: a torn job file is kept for the operator.
                path.rename(path.with_suffix(".corrupt"))
                continue
            self.jobs[job.job_id] = job
        self.refresh()

    def _save(self, job: Job) -> None:
        path = self.jobs_dir / f"{job.group}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(job.document()), encoding="utf-8")
        os.replace(temporary, path)

    def _forget(self, job: Job) -> None:
        try:
            (self.jobs_dir / f"{job.group}.json").unlink()
        except FileNotFoundError:
            # diagnostic-expected: the job file was already removed.
            pass
        self.jobs.pop(job.job_id, None)

    # -- tracking ------------------------------------------------------------
    def _track(self, job: Job, table: Dict[int, Proc]) -> bool:
        """Grow and prune one job's tree from a fresh table. True if it changed."""

        before = dict(job.tracked)
        live = {
            pid: start
            for pid, start in job.tracked.items()
            if pid in table and table[pid].start == start and not table[pid].zombie
        }
        leaders = self._owned_leaders(job, table, live)
        user = os.getuid()
        # Parents start before their children, so one ordered pass usually
        # reaches a fixed point; repeat until nothing new joins.
        ordered = sorted(table.values(), key=lambda proc: proc.start)
        changed = True
        while changed:
            changed = False
            for proc in ordered:
                if proc.pid in live or proc.zombie or proc.pid <= 1:
                    continue
                parent = table.get(proc.ppid)
                joined = (
                    parent is not None
                    and live.get(proc.ppid) == parent.start
                    and proc.start >= parent.start
                )
                # A process that left the tree (its parent exited) but kept
                # the command's process group or session still belongs to it.
                # A leader itself is known only by its recorded start time, so
                # a later process that reuses its pid is not mistaken for it.
                mine = user in (proc.uid, proc.ruid) and proc.pid not in leaders
                if not joined and mine and leaders and proc.pgid in leaders:
                    joined = True
                if not joined and mine and leaders and _session(proc.pid) in leaders:
                    joined = True
                # A descendant that detached into its own session after its
                # parents exited still carries the command's environment.
                if not joined and mine and self._mark(proc) == job.group:
                    joined = True
                if joined:
                    live[proc.pid] = proc.start
                    changed = True
        # A group with no process of this job left is over; its number is free
        # for any other process, so it is forgotten rather than matched later.
        # A command not yet reaped here still reserves its number.
        held = self._groups_of(live, table)
        kept = [pid for pid in job.leaders if pid in held or pid in job.processes]
        changed_leaders = kept != job.leaders
        job.tracked, job.leaders, job.confirmed = live, kept, set(kept)
        return live != before or changed_leaders

    @staticmethod
    def _groups_of(live: Dict[int, int], table: Dict[int, Proc]) -> Set[int]:
        """The process groups and sessions the given live processes are in."""

        groups: Set[int] = set()
        for pid in live:
            groups.add(table[pid].pgid)
            session = _session(pid)
            if session is not None:
                groups.add(session)
        return groups

    def _owned_leaders(
        self, job: Job, table: Dict[int, Proc], live: Dict[int, int]
    ) -> Set[int]:
        """The saved leaders whose session or group is still this job's."""

        held = self._groups_of(live, table)
        owned = set()
        for pid in job.leaders:
            if pid in held or pid in job.processes:
                owned.add(pid)
            elif pid in job.confirmed:
                # Seen a moment ago, so a member that forked and lost its
                # parent since then belongs here, unless a new process already
                # leads under this number.
                proc = table.get(pid)
                if proc is None or proc.zombie:
                    owned.add(pid)
        return owned

    def _mark(self, proc: Proc) -> str:
        key = (proc.pid, proc.start)
        if key not in self.marks:
            arguments = self.table.environment(proc.pid)
            prefix = f"\0{JOB_MARKER}=".encode()
            found = arguments.find(prefix)
            group = ""
            if found >= 0:
                end = arguments.find(b"\0", found + len(prefix))
                group = arguments[found + len(prefix) : end].decode("ascii", "replace")
            self.marks[key] = group
        return self.marks[key]

    def _prune_marks(self, table: Dict[int, Proc]) -> None:
        for pid, start in list(self.marks):
            proc = table.get(pid)
            if proc is None or proc.start != start:
                del self.marks[(pid, start)]

    def _measure(self, job: Job) -> int:
        total = unreadable = 0
        for pid in job.tracked:
            size = self.table.footprint(pid)
            if size is None:
                unreadable += 1
            else:
                total += size
        job.current, job.unreadable = total, unreadable
        job.peak = max(job.peak, total)
        return total

    def refresh(self) -> Dict[int, Proc]:
        with self.lock:
            # Read under the lock: a table older than a spawn would lack it.
            table = self.table.scan()
            for job in list(self.jobs.values()):
                if self._track(job, table):
                    self._save(job)
        return table

    def sample(self) -> None:
        """One watchdog pass: track every job's tree and enforce its limit."""

        with self.lock:
            table = self.table.scan()
            self._prune_marks(table)
            for job in list(self.jobs.values()):
                changed = self._track(job, table)
                peak = job.peak
                if job.tracked and self._measure(job) > job.max_bytes:
                    job.kills += 1
                    self._save(job)
                    self._kill_tree(job)
                elif changed or job.peak != peak:
                    self._save(job)

    def _signal(self, job: Job, value: int) -> None:
        table = self.table.scan()
        self._track(job, table)
        for pid, start in list(job.tracked.items()):
            proc = table.get(pid)
            if proc is None or proc.start != start:
                continue
            try:
                os.kill(pid, value)
            except OSError:
                # diagnostic-expected: the process exited before the signal.
                continue

    def _kill_tree(self, job: Job) -> None:
        """Kill every tracked process and verify the tree is gone."""

        deadline = time.monotonic() + KILL_VERIFY_SECONDS
        while True:
            # Stop first so nothing forks between the scan and the kill.
            self._signal(job, signal.SIGSTOP)
            self._signal(job, signal.SIGKILL)
            # Only a live leader's group: its pid may since have been reused.
            for leader in [pid for pid in job.leaders if pid in job.tracked]:
                try:
                    os.killpg(leader, signal.SIGKILL)
                except OSError:
                    # diagnostic-expected: the process group is already empty.
                    pass
            for process in list(job.processes.values()):
                try:
                    process.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    # diagnostic-expected: the reaper thread collects it.
                    pass
            table = self.table.scan()
            self._track(job, table)
            if not job.tracked:
                job.current = 0
                return
            if time.monotonic() > deadline:
                raise RunnerError(
                    "unverified",
                    f"{len(job.tracked)} tracked processes did not exit after SIGKILL",
                )
            time.sleep(0.02)

    # -- operations ------------------------------------------------------------
    def info(self) -> Dict[str, Any]:
        return {
            "protocol": PROTOCOL,
            "authority": "mac-watchdog:" + self.authority,
            "enforcement": ENFORCEMENT,
            "kernel_enforced": False,
            # The command's process tree is tracked and killed, but the login
            # user can still reach it; see the module docstring.
            "protected_process_tree": False,
            "tracked_process_tree": True,
            "explicit_swap": True,
            "pressure_threshold": False,
            "live_update": True,
            "capacity_bytes": self.capacity,
            "sample_seconds": SAMPLE_SECONDS,
        }

    def _job(self, job_id: Any) -> Job:
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            raise RunnerError("invalid", "job identity is invalid")
        job = self.jobs.get(job_id)
        if job is None:
            raise RunnerError("absent", "the job group does not exist")
        return job

    @staticmethod
    def _limits(request: Dict[str, Any]) -> Tuple[int, int]:
        maximum, swap, high = (
            request.get("max_bytes"),
            request.get("swap_bytes"),
            request.get("high_bytes"),
        )
        if type(maximum) is not int or not MIN_JOB_BYTES <= maximum <= MAX_JOB_BYTES:
            raise RunnerError("invalid", "max_bytes is out of range")
        if type(swap) is not int or not 0 <= swap <= MAX_JOB_BYTES:
            raise RunnerError("invalid", "swap_bytes is out of range")
        if high is not None:
            raise RunnerError(
                "unsupported", "the macOS watchdog cannot apply a pressure threshold"
            )
        return maximum, swap

    def create(self, request: Dict[str, Any]) -> Dict[str, Any]:
        job_id = request.get("job_id")
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            raise RunnerError("invalid", "job identity is invalid")
        limits = self._limits(request)
        with self.lock:
            if job_id in self.jobs:
                raise RunnerError("conflict", "this job already owns a memory group")
            job = Job(job_id, limits)
            self.jobs[job_id] = job
            self._save(job)
            return job.report()

    def observe(self, request: Dict[str, Any]) -> Dict[str, Any]:
        job_id = request.get("job_id")
        with self.lock:
            if isinstance(job_id, str) and job_id not in self.jobs:
                return {"absent": True, "group_id": group_name(job_id)}
            job = self._job(job_id)
            self._track(job, self.table.scan())
            self._measure(job)
            return job.report()

    def update(self, request: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            job = self._job(request.get("job_id"))
            job.max_bytes, job.swap_bytes = self._limits(request)
            self._save(job)
            return job.report()

    def remove(self, request: Dict[str, Any]) -> Dict[str, Any]:
        job_id = request.get("job_id")
        with self.lock:
            if isinstance(job_id, str) and job_id not in self.jobs:
                return {
                    "absent": True,
                    "group_id": group_name(job_id),
                    "group_empty": True,
                }
            job = self._job(job_id)
            self._track(job, self.table.scan())
            self._measure(job)
            final = job.report()
            self._kill_tree(job)
            final.update(
                populated=False,
                group_empty=True,
                current_bytes=0,
                process_count=0,
                oom_kill_count=job.kills,
                watchdog_kill_count=job.kills,
                peak_bytes=job.peak,
            )
            self._forget(job)
            return final

    def spawn(self, request: Dict[str, Any], fds: List[int], connection) -> None:
        argv, cwd, environment = (
            request.get("argv"),
            request.get("cwd"),
            request.get("env") or {},
        )
        try:
            if (
                not isinstance(argv, list)
                or not 1 <= len(argv) <= 4096
                or not all(isinstance(item, str) and "\0" not in item for item in argv)
            ):
                raise RunnerError("invalid", "argv is invalid")
            if not isinstance(cwd, str) or not cwd.startswith("/") or "\0" in cwd:
                raise RunnerError("invalid", "cwd must be absolute")
            if not isinstance(environment, dict) or not all(
                isinstance(key, str)
                and ENV_KEY.fullmatch(key)
                and isinstance(value, str)
                and "\0" not in value
                for key, value in environment.items()
            ):
                raise RunnerError("invalid", "environment is invalid")
            if len(fds) != 3:
                raise RunnerError("invalid", "stdin, stdout and stderr are required")
            with self.lock:
                job = self._job(request.get("job_id"))
                environment = dict(environment)
                environment[JOB_MARKER] = job.group
                try:
                    process = subprocess.Popen(
                        argv,
                        stdin=fds[0],
                        stdout=fds[1],
                        stderr=fds[2],
                        close_fds=True,
                        cwd=cwd,
                        env=environment,
                        start_new_session=True,
                    )
                except OSError as error:
                    # The child names the folder when entering it failed.
                    if error.filename != cwd:
                        raise
                    raise RunnerError(
                        "folder", f"The command was not run: cannot enter {cwd}"
                    ) from error
                # Tracked before it can fork: its own session and group are
                # its pid, and every later descendant is found from it.
                proc = self.table.read(process.pid)
                job.tracked[process.pid] = proc.start if proc is not None else 0
                if proc is None:
                    job.tracked.pop(process.pid, None)
                job.leaders.append(process.pid)
                # It may fork and exit before the first pass sees its group.
                job.confirmed.add(process.pid)
                job.processes[process.pid] = process
                self._save(job)
        finally:
            for descriptor in fds:
                os.close(descriptor)
        try:
            _send(connection, {"event": "started", "pid": process.pid})
        except OSError:
            # diagnostic-expected: the client left; the command stays tracked
            # and is still reaped here.
            process.wait()
            with self.lock:
                job.processes.pop(process.pid, None)
            return
        commands = threading.Thread(
            target=self._commands, args=(connection, job), daemon=True
        )
        commands.start()
        code = process.wait()
        with self.lock:
            job.processes.pop(process.pid, None)
        try:
            _send(connection, {"event": "exit", "returncode": code})
        except OSError:
            # diagnostic-expected: a vanished client cannot receive the exit event.
            return
        commands.join()

    def _commands(self, connection, job: Job) -> None:
        reader = connection.makefile("rb")
        try:
            for line in reader:
                if len(line) > 4096:
                    return
                try:
                    command = json.loads(line)
                except ValueError:
                    # diagnostic-expected: malformed control input ends the channel.
                    return
                if not isinstance(command, dict) or command.get("op") != "signal":
                    continue
                value = SIGNALS.get(command.get("signal"))
                if value is not None:
                    with self.lock:
                        self._signal(job, value)
        except OSError:
            # diagnostic-expected: the client closed the signal channel.
            return

    # -- server ----------------------------------------------------------------
    def authorize(self, connection) -> None:
        # LOCAL_PEERCRED / LOCAL_PEERPID on SOL_LOCAL (0).
        credentials = connection.getsockopt(0, 0x001, 76)
        _version, uid = struct.unpack_from("<II", credentials)
        if uid not in {os.getuid(), 0}:
            raise RunnerError("forbidden", "this client may not use the memory runner")
        pid = struct.unpack("<i", connection.getsockopt(0, 0x002, 4))[0]
        table = self.refresh()
        with self.lock:
            tracked = {p for job in self.jobs.values() for p in job.tracked}
        current: Optional[int] = pid
        seen = set()
        while current and current > 1 and current not in seen:
            if current in tracked:
                raise RunnerError(
                    "forbidden", "managed workloads cannot control the runner"
                )
            seen.add(current)
            proc = table.get(current)
            current = proc.ppid if proc is not None else None

    def handle(self, connection) -> None:
        with self.lock:
            self.active += 1
            self.last_activity = time.monotonic()
        try:
            self.authorize(connection)
            message, fds = _receive(connection)
            operation = message.get("op")
            if operation == "spawn":
                self.spawn(message, fds, connection)
                return
            for descriptor in fds:
                os.close(descriptor)
            handler = {
                "info": lambda _request: self.info(),
                "create": self.create,
                "observe": self.observe,
                "update": self.update,
                "remove": self.remove,
            }.get(str(operation))
            if handler is None:
                raise RunnerError("invalid", "unknown operation")
            _send(connection, {"ok": True, "result": handler(message)})
        except RunnerError as error:
            # diagnostic-expected: refusals are reported to the client.
            _reply_error(connection, error.code, error.detail)
        except Exception as error:  # noqa: BLE001 - report, never crash the daemon
            # diagnostic-expected: unexpected failures are reported and the daemon keeps serving.
            _reply_error(connection, "failed", f"{type(error).__name__}: {error}")
        finally:
            with self.lock:
                self.active -= 1
                self.last_activity = time.monotonic()
            try:
                connection.close()
            except OSError:
                # diagnostic-expected: the client already closed its connection.
                pass

    def _loop(self) -> None:
        while True:
            time.sleep(SAMPLE_SECONDS)
            try:
                if self.jobs:
                    self.sample()
            except Exception as error:  # noqa: BLE001 - keep watching
                # diagnostic-expected: one failed pass is logged and the next one runs.
                print(f"sample failed: {type(error).__name__}: {error}", flush=True)

    def idle(self) -> bool:
        with self.lock:
            return (
                not self.jobs
                and not self.active
                and time.monotonic() - self.last_activity > IDLE_EXIT_SECONDS
            )

    def serve(self) -> int:
        lock = os.open(self.state / "daemon.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # diagnostic-expected: another supervisor already serves this state.
            return 0
        self.prepare()
        # A relative bind avoids the 104-byte socket path limit.
        os.chdir(self.state)
        # The installer stops an idle supervisor by this pid after an upgrade.
        Path("daemon.pid").write_text(str(os.getpid()), encoding="ascii")
        try:
            os.unlink(SOCKET_NAME)
        except FileNotFoundError:
            # diagnostic-expected: no stale socket exists to replace.
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous = os.umask(0o177)
        try:
            server.bind(SOCKET_NAME)
        finally:
            os.umask(previous)
        server.listen(socket.SOMAXCONN)
        server.settimeout(5.0)
        threading.Thread(target=self._loop, daemon=True).start()
        print(json.dumps({"event": "ready", **self.info()}), flush=True)
        while True:
            try:
                connection, _ = server.accept()
            except socket.timeout:
                # diagnostic-expected: periodic wake-up for the idle check.
                if self.idle():
                    with self.lock:
                        if not self.jobs and not self.active:
                            os.unlink(SOCKET_NAME)
                            os.unlink("daemon.pid")
                            server.close()
                            print(json.dumps({"event": "idle-exit"}), flush=True)
                            return 0
                continue
            connection.settimeout(None)
            threading.Thread(
                target=self.handle, args=(connection,), daemon=True
            ).start()


def _receive(connection) -> Tuple[Dict[str, Any], List[int]]:
    buffer = b""
    fds: List[int] = []
    try:
        while not buffer.endswith(b"\n"):
            data, received, _flags, _address = socket.recv_fds(connection, 65536, 8)
            fds.extend(received)
            if not data:
                break
            buffer += data
            if len(buffer) > MAX_REQUEST_BYTES:
                raise RunnerError("invalid", "request is too large")
        try:
            message = json.loads(buffer)
        except ValueError as error:
            raise RunnerError("invalid", "request is not JSON") from error
        if not isinstance(message, dict):
            raise RunnerError("invalid", "request must be an object")
    except BaseException:
        for descriptor in fds:
            os.close(descriptor)
        raise
    return message, fds


def _send(connection, document: Dict[str, Any]) -> None:
    connection.sendall(json.dumps(document, separators=(",", ":")).encode() + b"\n")


def _reply_error(connection, code: str, detail: str) -> None:
    try:
        _send(connection, {"ok": False, "error": code, "detail": detail[:2000]})
    except OSError:
        # diagnostic-expected: the client already closed its connection.
        pass


# -- client (run over SSH as the login user) -------------------------------------


def default_state() -> Path:
    return Path(os.path.abspath(__file__)).parent / "state"


def _connect(state: Path) -> socket.socket:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.getcwd()
    try:
        os.chdir(state)
        connection.connect(SOCKET_NAME)
        return connection
    except OSError:
        connection.close()
        raise
    finally:
        os.chdir(previous)


def _start_supervisor(state: Path) -> None:
    """Start the supervisor detached from this SSH session, once."""

    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    starter = os.open(state / "start.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(starter, fcntl.LOCK_EX)
        try:
            _connect(state).close()
            return
        except OSError:
            # diagnostic-expected: no supervisor is listening yet.
            pass
        log = os.open(
            state / "watchdog.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
        )
        try:
            subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    os.path.abspath(__file__),
                    "serve",
                    "--state-dir",
                    str(state),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True,
                cwd="/",
                start_new_session=True,
            )
        finally:
            os.close(log)
        deadline = time.monotonic() + START_WAIT_SECONDS
        while time.monotonic() < deadline:
            try:
                _connect(state).close()
                return
            except OSError:
                # diagnostic-expected: the supervisor is still starting.
                time.sleep(0.05)
        raise RunnerError("unavailable", "the macOS memory watchdog did not start")
    finally:
        os.close(starter)


def _client_connect(state: Path) -> socket.socket:
    try:
        return _connect(state)
    except OSError:
        # diagnostic-expected: start the supervisor on first use.
        _start_supervisor(state)
        return _connect(state)


def _client_request() -> Dict[str, Any]:
    buffer = b""
    while not buffer.endswith(b"\n"):
        chunk = os.read(0, 65536)
        if not chunk:
            break
        buffer += chunk
        if len(buffer) > MAX_REQUEST_BYTES:
            raise RunnerError("invalid", "request is too large")
    try:
        request = json.loads(buffer)
    except ValueError as error:
        raise RunnerError("invalid", "request is not JSON") from error
    if not isinstance(request, dict) or request.get("op") not in CLIENT_OPERATIONS:
        raise RunnerError("invalid", "unknown operation")
    return request


def _client_refuse(code: str, detail: str) -> int:
    sys.stderr.write(f"{CLIENT_MARKER} {code}: {detail[:2000]}\n")
    sys.stderr.flush()
    return CLIENT_REFUSED


def _relay(source: int, target: int) -> None:
    try:
        while True:
            chunk = os.read(source, 65536)
            if not chunk:
                break
            view = memoryview(chunk)
            while view:
                view = view[os.write(target, view) :]
    except OSError:
        # diagnostic-expected: the SSH channel closed; the command stays tracked.
        pass
    finally:
        os.close(source)


# Like sshd: a login whose home directory cannot be entered starts in "/". A
# command for a named folder enters it itself and stops when it cannot.
LOGIN_COMMAND = (
    'cd -- "${HOME:-/}" 2>/dev/null || :; unset OLDPWD; exec /bin/sh -c "$1"'
)


def _client_spawn(state: Path, request: Dict[str, Any]) -> int:
    command = request.get("command")
    if not isinstance(command, str) or not command or "\0" in command:
        return _client_refuse("invalid", "command is invalid")
    environment = {
        key: value
        for key, value in os.environ.items()
        if ENV_KEY.fullmatch(key) and "\0" not in value
    }
    message = {
        "op": "spawn",
        "job_id": request.get("job_id"),
        "argv": ["/bin/sh", "-c", LOGIN_COMMAND, "sh", command],
        "cwd": "/",
        "env": environment,
    }
    try:
        connection = _client_connect(state)
    except (OSError, RunnerError) as error:
        # diagnostic-expected: an absent supervisor is refused to Core as unavailable.
        return _client_refuse(
            "unavailable", f"the macOS memory watchdog is not running: {error}"
        )
    stdin = os.open(os.devnull, os.O_RDONLY)
    out_read, out_write = os.pipe()
    err_read, err_write = os.pipe()
    try:
        socket.send_fds(
            connection,
            [json.dumps(message, separators=(",", ":")).encode() + b"\n"],
            [stdin, out_write, err_write],
        )
    finally:
        for descriptor in (stdin, out_write, err_write):
            os.close(descriptor)
    relays = [
        threading.Thread(target=_relay, args=(out_read, 1), daemon=True),
        threading.Thread(target=_relay, args=(err_read, 2), daemon=True),
    ]
    for relay in relays:
        relay.start()
    code: Optional[int] = None
    try:
        for line in connection.makefile("rb"):
            event = json.loads(line)
            if not isinstance(event, dict):
                break
            if event.get("ok") is False:
                return _client_refuse(
                    str(event.get("error") or "failed"), str(event.get("detail") or "")
                )
            if event.get("event") == "exit" and type(event.get("returncode")) is int:
                code = event["returncode"]
                break
    except (OSError, ValueError):
        # diagnostic-expected: a lost supervisor connection is reported below.
        pass
    finally:
        connection.close()
    deadline = time.monotonic() + CLIENT_DRAIN_SECONDS
    for relay in relays:
        relay.join(max(0.0, deadline - time.monotonic()))
    if code is None:
        return _client_refuse("unavailable", "the macOS memory watchdog disconnected")
    return 128 - code if code < 0 else code


def client_main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="Nebula macOS memory watchdog client")
    parser.add_argument("--socket", default=None, help="state directory override")
    parser.add_argument("--state-dir", default=None)
    arguments = parser.parse_args(argv)
    state = Path(arguments.state_dir or arguments.socket or default_state())
    try:
        request = _client_request()
    except RunnerError as error:
        # diagnostic-expected: a malformed request is refused to Core.
        return _client_refuse(error.code, error.detail)
    if request["op"] == "spawn":
        return _client_spawn(state, request)
    try:
        connection = _client_connect(state)
    except (OSError, RunnerError) as error:
        # diagnostic-expected: an absent supervisor is reported to Core as unavailable.
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "unavailable",
                    "detail": f"the macOS memory watchdog is not running: {error}",
                }
            ),
            flush=True,
        )
        return 0
    try:
        _send(connection, request)
        line = connection.makefile("rb").readline()
    finally:
        connection.close()
    sys.stdout.buffer.write(line if line.endswith(b"\n") else line + b"\n")
    sys.stdout.flush()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["client"]:
        return client_main(argv[1:])
    if argv[:1] != ["serve"]:
        print(
            "usage: mac_memory_watchdog.py client|serve [--state-dir DIR]",
            file=sys.stderr,
        )
        return 2
    parser = argparse.ArgumentParser(description="Nebula macOS memory watchdog")
    parser.add_argument("--state-dir", default=None)
    arguments = parser.parse_args(argv[1:])
    if sys.platform != "darwin":
        print(json.dumps({"event": "unsupported", "detail": "macOS only"}), flush=True)
        return 3
    state = Path(arguments.state_dir or default_state())
    state.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        return Watchdog(state).serve()
    except RunnerError as error:
        # diagnostic-expected: an unsupported host is reported in the log.
        print(json.dumps({"event": "unsupported", "detail": error.detail}), flush=True)
        return 3


if __name__ == "__main__":
    sys.exit(main())
