"""Kernel process birth identities; PID reuse never authorizes cleanup."""

from __future__ import annotations

from collections.abc import Iterable
import ctypes
import errno
import functools
import os
from pathlib import Path
import signal
import sys


class ProcessIdentityUnavailable(RuntimeError):
    pass


@functools.cache
def pidfd_supported() -> bool:
    """Whether this host can pin a process with a Linux pidfd.

    Python builds without ``os.pidfd_open`` (some distributions of 3.11),
    kernels before 5.3, sandboxes whose seccomp policy rejects the call, and
    macOS all lack it. Those hosts use the portable birth-checked path below.
    """
    if (
        not sys.platform.startswith("linux")
        or not hasattr(os, "pidfd_open")
        or not hasattr(signal, "pidfd_send_signal")
    ):
        return False
    try:
        descriptor = os.pidfd_open(os.getpid())
    except OSError:
        # diagnostic-expected: a kernel or sandbox without pidfd selects the portable path.
        return False
    os.close(descriptor)
    return True


def _signal_if_same(pid: int, birth: str, selected_signal: int) -> bool:
    """Signal ``pid`` without a pidfd, only while it is the recorded process.

    The kernel birth is read immediately before the signal, so a reused PID
    is never mistaken for the worker. Without a pidfd nothing pins the PID
    between those two system calls: the recorded process would have to exit
    and the kernel reissue its PID to an unrelated process inside that gap,
    which needs the PID counter to wrap within microseconds.
    """
    if not same_process(pid, birth):
        return False
    try:
        os.kill(pid, selected_signal)
    except ProcessLookupError:
        # diagnostic-expected: the process exited after its birth was read.
        return False
    return True


def process_birth(pid: int) -> str | None:
    if type(pid) is not int or pid < 1:
        raise ValueError("a positive OS process identity is required")
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            # comm can contain spaces and parentheses; fields after its final
            # closing parenthesis begin at field3, with starttime at field22.
            fields = stat.rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                return None
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return f"linux:{boot}:{fields[19]}"
        except FileNotFoundError:
            # diagnostic-expected: an exited incarnation is absent or reaped.
            return None
        except (OSError, IndexError) as error:
            raise ProcessIdentityUnavailable(
                "the worker's kernel birth identity could not be read"
            ) from error
    if sys.platform == "darwin":

        class BsdInfo(ctypes.Structure):
            _fields_ = [
                ("prefix", ctypes.c_uint32 * 12),
                ("comm", ctypes.c_char * 16),
                ("name", ctypes.c_char * 32),
                ("suffix", ctypes.c_uint32 * 6),
                ("start_seconds", ctypes.c_uint64),
                ("start_microseconds", ctypes.c_uint64),
            ]

        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        library.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        info = BsdInfo()
        length = library.proc_pidinfo(
            pid, 3, ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info)
        )
        if length == ctypes.sizeof(info):
            return f"darwin:{info.start_seconds}:{info.start_microseconds}"
        if ctypes.get_errno() == errno.ESRCH:
            return None
        raise ProcessIdentityUnavailable(
            "the worker's kernel birth identity could not be read"
        )
    if os.name == "nt":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            *([ctypes.POINTER(wintypes.FILETIME)] * 4),
        ]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:
                return None
            raise ProcessIdentityUnavailable("the worker process cannot be inspected")
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        try:
            if not kernel.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(system),
                ctypes.byref(user),
            ):
                raise ProcessIdentityUnavailable(
                    "the worker birth timestamp is unavailable"
                )
            return f"windows:{created.dwHighDateTime}:{created.dwLowDateTime}"
        finally:
            kernel.CloseHandle(handle)
    raise ProcessIdentityUnavailable(
        "this host cannot verify detached worker identities"
    )


def same_process(pid: int, birth: str) -> bool:
    return process_birth(pid) == birth


def process_origin() -> str | None:
    """A PID lookup is authoritative only in the launcher's original namespace."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        if os.readlink("/proc/self") != str(os.getpid()):
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        namespace = Path("/proc/self/ns/pid").stat().st_ino
        return f"linux:{boot}:pidns:{namespace}"
    except OSError:
        # diagnostic-expected: hidden/foreign procfs cannot prove owner death.
        return None


def origin_boot(origin: str | None) -> str | None:
    """The kernel boot named by a ``process_origin()`` value, if it is one."""
    parts = origin.split(":") if isinstance(origin, str) else ()
    if (
        len(parts) == 4
        and parts[0] == "linux"
        and parts[1]
        and parts[2] == "pidns"
        and parts[3].isdigit()
    ):
        return parts[1]
    return None


def birth_boot(birth: str | None) -> str | None:
    """The kernel boot named by a Linux ``process_birth()`` value, if it is one."""
    parts = birth.split(":") if isinstance(birth, str) else ()
    if len(parts) == 3 and parts[0] == "linux" and parts[1] and parts[2].isdigit():
        return parts[1]
    return None


def origin_from_previous_boot(recorded: str | None, current: str | None) -> bool:
    """Whether every process launched under ``recorded`` ended with an older boot.

    The boot id is kernel-global rather than per-namespace, changes on every
    boot, and no process survives its kernel. A different PID namespace on the
    same boot proves nothing: the old namespace and its workers can still run.
    An origin that cannot be read (``None``) never proves anything either.
    """
    old, new = origin_boot(recorded), origin_boot(current)
    return old is not None and new is not None and old != new


# Same-boot namespaces the supervisor proved empty; see RuntimeProcessHost.
_ended_origins: frozenset[str] = frozenset()


def declare_ended_origins(origins: Iterable[str]) -> None:
    """Replace the launch namespaces whose every Core process has ended."""
    global _ended_origins
    _ended_origins = frozenset(origins)


def origin_ended(recorded: str | None, current: str | None) -> bool:
    """Whether every Core process launched under ``recorded`` has ended.

    True for an earlier kernel boot, and for a namespace of this boot that the
    supervisor declared ended from its workers' released lifetime locks.
    """
    return origin_from_previous_boot(recorded, current) or (
        current is not None and recorded != current and recorded in _ended_origins
    )


def launch_owner_ended(origin: str | None, pid: int, birth: str) -> bool:
    """Kernel-level proof that a recorded launching process has ended.

    In its own PID namespace the exact birth is checked; a parseable earlier
    kernel boot proves it ended with that kernel on this host (callers need
    lease evidence for hosts sharing the database), and so does a namespace
    the supervisor declared ended. Any other foreign namespace or an
    unreadable origin proves nothing.
    """
    current = process_origin()
    if origin_ended(origin, current):
        return True
    return current is not None and origin == current and not same_process(pid, birth)


def _session_of(pid: int) -> int | None:
    """The Linux session id of a live, non-zombie process, or None."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        # diagnostic-expected: an exited or unreadable process is not a session member.
        return None
    if fields[0] == "Z":
        return None
    return int(fields[3])


def kill_process_session(pid: int, birth: str) -> int:
    """SIGKILL one verified session leader and every process in its session.

    Workers start with ``start_new_session``, so their session id is their
    PID. The leader is pinned with a pidfd and its kernel birth checked
    before anything is signalled; while it lives, no other process can take
    its session id, so each member is matched by session and signalled
    through its own pidfd. Members go first so none can outlive a leader
    whose PID could then be reused. Returns the number of processes
    signalled; 0 when the leader is already gone or not the recorded
    incarnation. Never signals this process or its own session. Without
    pidfd support, the portable birth-checked path below is used instead.
    """
    if os.name != "posix":
        raise ProcessIdentityUnavailable(
            "forced worker retirement requires a POSIX process session"
        )
    if pid in (os.getpid(), os.getppid()) or pid == os.getsid(0):
        raise ProcessIdentityUnavailable(
            "refusing to signal this supervisor or its own session"
        )
    if not pidfd_supported():
        return _kill_session_without_pidfd(pid, birth)
    try:
        leader = os.pidfd_open(pid)
    except ProcessLookupError:
        # diagnostic-expected: the worker exited before its pidfd was opened.
        return 0
    try:
        if not same_process(pid, birth):
            return 0
        signalled = 0
        if _session_of(pid) == pid:
            for entry in os.listdir("/proc"):
                if not entry.isdigit() or int(entry) == pid:
                    continue
                member = int(entry)
                if _session_of(member) != pid:
                    continue
                try:
                    descriptor = os.pidfd_open(member)
                except ProcessLookupError:
                    # diagnostic-expected: a session member exited first.
                    continue
                try:
                    # Re-read after pinning: the PID now cannot be reused.
                    if _session_of(member) == pid:
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                        signalled += 1
                except ProcessLookupError:
                    # diagnostic-expected: a session member exited first.
                    pass
                finally:
                    os.close(descriptor)
        try:
            signal.pidfd_send_signal(leader, signal.SIGKILL)
        except ProcessLookupError:
            # diagnostic-expected: the leader exited on its own meanwhile.
            return signalled
        return signalled + 1
    finally:
        os.close(leader)


def _kill_session_without_pidfd(pid: int, birth: str) -> int:
    """``kill_process_session`` for hosts without pidfd.

    The leader's birth is checked first. While that leader lives no other
    process can take its session or process-group id, so members are matched
    by that id and the leader's birth is checked again before each signal.
    Linux reads every session member from /proc; other POSIX hosts signal the
    leader's own process group, which the worker created with its session.
    """
    if not same_process(pid, birth):
        return 0
    signalled = 0
    if sys.platform.startswith("linux"):
        if _session_of(pid) == pid:
            for entry in os.listdir("/proc"):
                if not entry.isdigit() or int(entry) == pid:
                    continue
                member = int(entry)
                # Leader first, then the member's session right before its signal.
                if not same_process(pid, birth) or _session_of(member) != pid:
                    continue
                try:
                    os.kill(member, signal.SIGKILL)
                    signalled += 1
                except ProcessLookupError:
                    # diagnostic-expected: a session member exited first.
                    pass
    else:
        try:
            group = os.getpgid(pid)
        except ProcessLookupError:
            # diagnostic-expected: the leader exited before its group was read.
            return 0
        if group == pid and same_process(pid, birth):
            # The group holds the leader and the processes it started.
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                # diagnostic-expected: the whole group exited first.
                return 0
            return 1
    return signalled + int(_signal_if_same(pid, birth, signal.SIGKILL))


def signal_process(pid: int, birth: str, selected_signal: int = signal.SIGTERM) -> bool:
    if not pidfd_supported():
        if os.name != "posix":
            raise ProcessIdentityUnavailable(
                "use authenticated worker shutdown on this host"
            )
        return _signal_if_same(pid, birth, selected_signal)
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        # diagnostic-expected: a worker can exit before its pidfd is opened.
        return False
    try:
        if not same_process(pid, birth):
            return False
        signal.pidfd_send_signal(descriptor, selected_signal)
        return True
    finally:
        os.close(descriptor)
