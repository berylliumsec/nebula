# Compute memory budgets

Open **Settings → Automation → Memory budgets**, or ask Butler to open Memory
budgets. Settings are host-wide across projects and runtime versions. Values use
GiB (1 GiB = 1,073,741,824 bytes); Core stores exact integer bytes. The minimum
job ceiling is 16 MiB. The page shows administrator maxima, host capacity and the
minimum reserve for Core, SQL, indexes and essential services.

When independent runtimes are resident, Core also shows their declared reserved
memory and the current minimum Core reserve. A budget save cannot remove capacity
reserved by those processes. New runtime starts serialize with policy edits; an
expired heartbeat alone does not free their reserve. Graceful verified retirement
or a verified failed-start cleanup does. If older runtime records exceed the
saved reserve, new compute waits until you increase Core reserve or retire an
inactive runtime. Existing job limits stay unchanged. This service accounting is
separate from each compute job's kernel-enforced limits.

## Core reserve and project workers

Each project in use runs its own worker, and every resident worker (and the API
worker) holds 256 MiB of the Core reserve. A Core whose policy was never saved
sizes its default reserve from host memory: the administrator's services floor
plus a quarter of the host's capacity (its cgroup limit when Core runs in one)
for resident workers, at least 3 and at most 16 workers, and no more than the
PostgreSQL connection budget's declared processes allow. A 16 GiB host gets
2 GiB plus 16 × 256 MiB = 6 GiB; a host of 2 GiB or less keeps the earlier
default of 3 workers. Increasing the reserve leaves less for compute jobs.

A saved policy is never changed. A policy whose last change was Core's own
default (revision 1, or a recorded `policy.default_sized` change) is raised to
this size when Core starts; the audit history records it. The reserve only
grows, and never takes memory charged to compute jobs.

When the reserve is full and a project needs a worker (a sent message, queued
project work, an open project view or a storage alert), Core retires the least
recently used resident worker whose project runs nothing, has no open view and
no pending work, at once and without waiting for its idle grace. Open chats stay
saved; that project gets a worker again when it is opened or used. A worker with
running chats, goals, missions, terminals or other unresolved work is never
retired for this. If every resident worker is busy, the project shows
**Waiting for memory** with the projects holding it, and its requests fail after
3 minutes (`NEBULA_WORKER_MEMORY_WAIT_SECONDS`, 10–3600) with a message naming
those projects; nothing of them ran. Send it again when one finishes, or
increase Core reserve to run more projects at once. A request still waiting
when Core stops stays saved and runs after the restart; it never blocks
`runtime-stop`.

Set a per-job ceiling, an explicit swap allowance (zero by default), an optional
pressure threshold where a runner supports it, and a total job budget. The total
reserves each job's ceiling **plus swap** before launch; Host commands under a
runner with a total limit start with less (see below). Increasing the Core
reserve reduces available job capacity. Dedicated network/loopback helpers have
an additional 64 MiB reservation and explicit zero swap; their capacity stays
charged until their removal is verified. Visible current and ancestor cgroup
limits and the runner's reported capacity constrain available host capacity.
Admission uses SQL transactions across
all workers; available-memory samples never substitute for kernel limits.

Environment defaults replace the host default. Enabled execution profiles can
override their environment default. Job-specific requests may only lower the
selected ceiling and swap, and cannot remove or raise a pressure threshold.
Administrator ceilings bound every layer. Unsupported pressure thresholds are
rejected; they are never silently ignored.

Save reads the policy back from Core with its revision. A concurrent edit returns
a conflict; keep or discard your draft after reading the new values. Refresh and
Core restart retain the saved policy and memory-failure records. Saved policy
applies to **new jobs**. Queued and running jobs retain their recorded snapshot.
Lowering the total below existing reservations reports draining and queues new
work until capacity becomes available.

## Observe and change a running worker

The Compute jobs list distinguishes the policy snapshot, verified worker limits,
current measured usage, available peak measurements, pending application and
failures. Measurements are timestamped observations; missing usage is unknown.
Charged jobs appear before queued work and finished history. If the bounded list
reaches its display limit, Settings and Butler report that more jobs may exist.
Approaching-limit status uses 80% of the observed ceiling. Click **Check
enforcement** for a profile to inspect current support; every actual launch still
requires its own kernel readback before computation is released.

**Change this running job's limits** is separate from saving policy. It uses the
job's current revision. Lowering memory, swap or a pressure threshold can kill
the job and requires explicit acknowledgement. Increases reserve the largest
possible intermediate RAM-plus-swap combination before application. Reductions
release capacity only after kernel readback. A lost or failed application stays
pending, failed or uncertain; it is never reported as applied from configuration.

`memory_limit_exceeded` requires positive kernel/container OOM evidence for the
identified resource group. Exit 137 or signal 9 alone is insufficient. Logs and
completed artifacts remain in the original execution. Review them, change the
workload or budget, and retry explicitly. Nebula never increases a budget,
retries work or resumes a goal automatically after a memory failure. Reservations
remain charged after worker loss until trusted cleanup confirms the group gone.

Core records the launch process's kernel birth identity, a fingerprint of the
owning runner, and immutable workload/helper container IDs before releasing
computation. Its recovery loop never stops a live owner's work. When a Host or
SSH job is uncertain because its runner could not be reached (for example, the
SSH host rebooted), the loop asks that same runner again once it answers, and
releases the capacity only when the group is gone or empty. A group that still
has processes stays charged until they exit. After a verified owner
death it removes the recorded groups, verifies cleanup, and only then releases
capacity. It does not replay the job. A changed or unreachable runner, or a
crash before group creation was acknowledged, leaves capacity charged with an
uncertain outcome until trusted reconciliation can establish cleanup.
Automatic recovery currently requires a comparable Linux PID namespace and the
original Docker daemon ID or Podman store. Foreign or hidden process namespaces
and runners without a stable authority identity require a trusted runner-agent
integration; they never become cleanup proof merely because a PID or container is
absent.

### Rootless Podman

Managed container jobs run on Docker and on rootless Podman running locally on
Linux. Podman has no daemon, so Core identifies the container store instead: it
writes a small random marker, `.nebula-memory-authority`, into Podman's storage
directory. If that store is reset or replaced, jobs recorded against it stay
charged. Do not delete the marker while jobs are running. Podman connections,
sockets and Podman Machine stay held, because Core cannot check their store.

Podman must be able to use the cgroup-v2 memory controller. Check it as the
account that runs Core; the output must include `memory`:

```bash
podman info --format '{{.Host.CgroupControllers}}'
```

When Core and rootless Podman run inside a container, that container needs a
writable cgroup of its own, for example with `--cgroupns=private
--security-opt unmask=/sys/fs/cgroup` on Podman, or `--privileged`. Its
entrypoint must also delegate the controllers before starting Core, as the
account that runs Core:

```sh
mkdir -p /sys/fs/cgroup/core
for pid in $(cat /sys/fs/cgroup/cgroup.procs); do
  echo "$pid" > /sys/fs/cgroup/core/cgroup.procs 2>/dev/null || true
done
echo "+cpu +memory +pids" > /sys/fs/cgroup/cgroup.subtree_control
```

An image that is not based on Podman's own, such as Ubuntu 24.04, needs more.
Without `--privileged`, start it with:

```text
--device /dev/fuse --device /dev/net/tun --cap-add SYS_ADMIN
--security-opt label=disable --security-opt unmask=ALL --cgroupns=private
```

Its `newuidmap` and `newgidmap` need file capabilities instead of the setuid
bit: `chmod u-s /usr/bin/newuidmap /usr/bin/newgidmap`, then
`setcap cap_setuid+ep /usr/bin/newuidmap` and
`setcap cap_setgid+ep /usr/bin/newgidmap`. Keep Podman's storage on a volume and
`XDG_RUNTIME_DIR` on a tmpfs.

Restarting that container gives Core a new process namespace. Core settles a job
that was running at that moment once it has shown that every worker of the old
container ended; workers started before 3.0.85 cannot show that, so their jobs
stay charged as uncertain until the host restarts.

## Butler actions

Butler discovers the typed actions `nebula.settings.memory_budget`,
`memory_usage`, `set_memory_budget`, `verify_memory_job` and `apply_memory_limit`
through its normal capabilities search and describe tools. These actions use
the same authenticated `/api/v1/memory-budgets` routes as Settings. No manual
configuration-file edit is required. A policy update includes the observed
`expected_revision` and preserves unrelated fields. Audit history records the
trusted actor, scope, previous and proposed values and application result.

Requests such as “Limit each worker to 4 GiB,” “Reduce the total worker budget to
12 GiB,” and “Show which jobs are approaching their limits” use those actions.
Butler reports saved settings separately from verified worker application and
reads the job again after a running-limit action.

## Enforcement and remaining runner dependencies

Dedicated OCI jobs verify cgroup-v2 memory.max, explicit memory.swap.max,
read-only cgroup controls, dropped capabilities and no-new-privileges before
receiving a release signal. Descendants share the container's group. The current
OCI adapter supports explicit running RAM/swap changes, and reports memory.high
as unavailable. Startup creation and workload release are separate, so a lost
startup response never authorizes unrestricted computation.

Managed computation uses the unprivileged container identity. Owner-mapped
read-only tools, including the current debugger adapter, are held until an
adapter can exclude host data and control sockets from exported filesystems.
A read-only bind does not prevent communication with a Unix socket. Injecting
an older PDF pool likewise cannot bypass the protected execution boundary.

An automation or Docker Notebook session is a persistent **worker job**: all its
commands, background children and Notebook kernels share its frozen worker
budget. Capacity remains reserved until that worker and every descendant are
removed. New commands inside it do not create a fresh worker or reset its budget.

The local search service is one persistent `web_search_service` job in the total
job budget. Queries share its existing reservation; they add no per-query charge.
Its selected profile/default may lower the service's 512 MiB RAM ceiling; swap
is explicitly zero. It receives the same pre-launch kernel proof, live-limit
controls and verified cleanup as other managed jobs. It has no additional
search-specific runtime/Core-reserve charge; the administrator's Core/SQL floor
is unchanged. Stop, idle retirement or host shutdown releases capacity only after
the identified group is gone. An idle project worker retires 5 minutes after its
project's last request (`NEBULA_IDLE_WORKER_GRACE_SECONDS`), or at once while
another project waits for a worker Core could not place. Changing saved policy applies on the next service
start; a running-limit change remains a separate explicit action.

Installing web search downloads its official image when it is missing; starting
the service uses only that verified image. Preparing the Kali runtime downloads
the official base and builds the workstation image when either is missing. These
downloads and builds are not memory-budget jobs. On Podman, build steps are
limited to 4 GiB; Docker has no per-build memory option, so a Docker build uses
the daemon's own limits.

Host commands use the protected local memory runner described below. Report
PDFs use it too: each render is one `report_pdf` job whose helper process
(`nebula.v3.report_pdf_helper`) lays out the saved snapshot inside the job's
kernel-limited group and returns the PDF on stdout; the reservation is released
once the runner verifies the group is empty. Without that runner a render is
held. Host Notebook kernels still need that runner integration; SSH commands use the remote memory runner described
below, and hosts without one stay held; interactive terminals
need a memory-managed PTY adapter. Unsupported paths are
held or rejected with a durable explanation. They cannot fall back to a host
thread, raw shell or SSH after queue failure. These integrations require explicit
runner support and environment-specific validation before they are supported.
Native vendor harnesses may use their bounded vendor adapter lifecycle without
a Nebula memory-runner limit; adapters with a managed opener continue using it.
Essential control operations are fixed internal actions such as runner info,
image inspection, kernel readback and removal; arbitrary commands cannot acquire
an administrative exemption by describing themselves as lightweight.

Validation uses small allocation workloads in an explicitly selected disposable
OCI daemon and isolated authenticated Core fixtures. A fixture's daemon health
does not certify production rootless isolation.

## Protected local runner for Host commands

On Linux, Host-mode commands run through `nebula-memory-runner@<user>`, a root
system service shipped in the Nebula DEB
(`/usr/lib/nebula/memory-runner/host_memory_runner.py`). Enable it once for the
account that runs Core:

```sh
sudo systemctl enable --now nebula-memory-runner@$USER
```

Core finds it at `/run/nebula-memory-runner/<user>.sock` (override with
`NEBULA_HOST_MEMORY_RUNNER_SOCKET`). Without a running runner, Host commands stay
held with that instruction; Settings reports the `local` environment as
unsupported. macOS has no equivalent kernel boundary, so Host commands remain
held there.

Each Host command session is one worker job. The runner creates a root-owned
cgroup-v2 group for it under the unit's delegated subtree, writes `memory.max`,
`memory.swap.max` and `memory.high`, and reports the kernel readback before any
process exists. Every command then starts inside that group as Core's OS user:

- The process is moved into the group before it runs anything but a fixed
  root-owned stage script, so every descendant, including `setsid`/`nohup`
  children, is charged to the job and removed with it.
- The workload has no capabilities, an empty bounding set, cleared
  supplementary groups and `no_new_privs`, so `sudo`, other setuid helpers and
  the `docker` group cannot leave the group. Root owns the group directories,
  so the workload cannot write `cgroup.procs` elsewhere.
- A command whose folder is missing or cannot be entered does not run: it ends
  with "The command was not run: cannot enter <folder>" and exit code 126. That
  includes a folder that Core's account may enter only through a supplementary
  group, because the command has none.
- A private mount namespace hides the runner socket, `/run/user/<uid>` (the
  user's systemd and D-Bus sockets) and container daemon sockets, and gives
  the job its own empty `/tmp/tmux-<uid>`, so `tmux` cannot open a window in a
  server that runs outside the job. The runner also refuses any client process
  that is inside a job group.
- An nftables table, `nebula_memory_runner_<uid>`, rejects TCP connections from
  job groups to this host's own sshd ports (any local address, including the
  LAN address). `ssh localhost` would otherwise open a login session whose
  processes start outside the group, with no memory limit or cleanup. The
  runner loads the table at start and reports `login_isolation` in its info; a
  host without `nft` keeps running commands, logs
  `login_isolation_unavailable` and reports `login_isolation: false`.
- Usage, peak and the kernel `oom_kill` count are sampled from the group.
  A positive `oom_kill` count ends the worker with `memory_limit_exceeded`; the
  next command starts a new worker with the same saved budget.
- All jobs together share one kernel limit: the job budget (Core reserve
  excluded) less what containers hold. Core sends it with every new group,
  before a container starts and when the budget is saved, and the runner reports
  `total_limit` in its info. When it is reached the kernel first drops file
  cache, then stops the command using the most memory; that command's result
  says the total was reached, not its own limit. Lowering the budget
  does not cut below what running commands use at that moment: the limit
  follows as their memory is freed.
- Running-limit changes are written to the group and read back.
- Cleanup writes `cgroup.kill`, waits for `populated 0` and removes the group
  before Core releases capacity. If Core dies, the reconciler asks the same
  runner (checked by its persistent instance authority) to remove the group,
  whose name is derived from the job identity.

Most Host commands use a small part of their limit. With a runner that reports
`total_limit`, a command therefore holds 512 MiB when it starts (or its limit,
if lower), and then what it is seen to use once that is more. The limit that
stops it is unchanged. A command whose use cannot be read for 30 seconds counts
in full. With an older runner every command holds its full limit, and
**Settings → Host commands** says so. To update it, replace
`/usr/lib/nebula/memory-runner/host_memory_runner.py` (the DEB does this) and
restart `nebula-memory-runner@<user>`; the restart stops running Host commands.
`NEBULA_HOST_COMMAND_START_MIB` changes the starting amount.

"Running at once" (default 8) is then usually what makes commands wait. Raise it
when the Core host has free processors: about one command per 1.3 GiB of job
budget kept total use inside the budget in measured agent work.

Remaining boundary: Host commands still run as Core's OS user with its
filesystem and network access. The runner prevents them from leaving the
memory group through the kernel, setuid programs, local service sockets, an
outside tmux server or a login to this host's sshd. It does not stop a command
from asking another network service to run work outside Nebula, for example
an SSH login to a second host that then logs back in to this one, or a
`screen` session that was already running outside the job.

## Remote runner for SSH commands

An SSH command runs through the same runner, installed on the SSH host as
`nebula-memory-runner@<login user>`. Core does not trust the remote host's
own reports beyond the kernel readback: it connects with the system `ssh`
and runs the runner's unprivileged `client` mode
(`python3 -I /usr/lib/nebula/memory-runner/host_memory_runner.py client`),
which forwards one JSON request on stdin to the root runner's socket. The
runner checks the SSH login user's peer credentials exactly as it checks Core's
locally.

- **Install.** Settings > Environments shows each host's memory runner. A
  Linux or macOS host without one shows "Commands held"; its details offer
  **Install memory runner**. On Linux it copies the runner and unit over SSH
  and enables it with `sudo -n`. It needs passwordless sudo on that host. Otherwise the dialog
  shows the commands to run by hand. Install restarts the runner only when its
  files changed or it is stopped. Butler cannot install it; it opens this
  control.
- **Budget.** Each SSH host has its own capacity domain
  (`ssh-memory-runner:<alias>`). Its jobs count against the smaller of the
  aggregate compute budget and the host's reported capacity minus the
  minimum reserve, never against Core's own host. Core's memory status lists
  only Core-host reservations.
- **Lifecycle.** Each command is one job group. Output is relayed through the
  SSH connection and the command's exit status is returned. Timeout,
  cancellation and failure remove the group (`cgroup.kill`, verified empty). A
  command that leaves a detached process keeps its reservation until the group
  is empty, checked every 30 seconds. Recovery after a Core crash asks the same
  remote runner to remove groups by job identity.
- **Connections.** Control operations share one SSH ControlMaster per host;
  each command uses its own connection, so killing a timed-out command cannot
  leave it attached to a shared master.
- **Unsupported hosts.** Hosts that are neither Linux nor macOS stay held. A
  host whose runner is missing or stopped is held with that explanation;
  nothing falls back to raw SSH. The only exception is the
  operator's temporary per-project override (`NEBULA_TEMP_UNMANAGED_COMMAND_PROJECT_IDS`),
  which bypasses admission and provides no containment.

## macOS SSH hosts: best-effort watchdog

macOS has no cgroups, so a Mac cannot get the kernel containment above. Its SSH
commands instead run under a **watchdog limit**: `mac_memory_watchdog.py`, a
stdlib-only supervisor that speaks the same `nebula.memory-runner/v1` client
protocol. Settings > Environments labels these hosts "Watchdog limit", never
"Memory limit", and the runner's `info` reports `enforcement: "watchdog"` and
`kernel_enforced: false`.

- **Install.** **Install memory runner** on a Mac copies the script to
  `~/Library/Application Support/Nebula/memory-runner/` as the login user. It
  needs no sudo and installs no launchd agent. It needs the Command Line Tools
  Python 3 (`/usr/bin/python3`, 3.9 or later); without it the dialog tells the
  operator to run `xcode-select --install` on the Mac and then retry. Core runs
  it as `/usr/bin/python3 -I … client`.
- **Supervisor.** The client mode starts the supervisor on first use, detached
  in its own session, so it outlives the SSH connection. It is started from SSH
  rather than launchd, so commands keep the macOS privacy (TCC) permissions a
  plain SSH command has. It keeps each job's tracked processes on disk under
  `state/jobs`, so `observe` and `remove` work from later connections and after
  a supervisor restart. It exits after 15 minutes with no jobs. Upgrading the
  script stops an idle supervisor; a busy one keeps running the old code until
  it goes idle.
- **Tracking.** Each command starts as `/bin/sh -c` in a new session, with
  `NEBULA_MEMORY_JOB=<group>` in its environment. A process joins the job when
  its parent is tracked, when it is in the command's session or process group,
  or when its exec environment (`KERN_PROCARGS2`) carries the job's marker.
  Tracked processes stay tracked after reparenting to launchd; each is
  remembered by PID and start time, so a reused PID is never mistaken for it.
  A session or process group counts only while a process of the job is in it.
  After a supervisor restart or a reboot, a saved group with no recognized
  process is dropped and its members are left alone unless they carry the
  job's marker.
- **Limit.** About every 0.25 s the watchdog sums the tracked processes'
  `phys_footprint` (`proc_pid_rusage`). Compressed and swapped pages are part of
  that footprint, so they count against `max_bytes` and the swap allowance is
  not added on top. Above the limit it stops and kills every tracked process,
  and the job settles as `memory_limit_exceeded`. A pressure threshold
  (`high_bytes`) cannot be applied, so a policy that sets one keeps Mac
  commands held.
- **Cleanup.** Timeout, cancel and `remove` stop and kill the tracked tree and
  report it empty only after no tracked process remains. A command that leaves a
  detached process keeps its reservation until that process exits, checked by
  the same 30 s settle as Linux.

Honest limits. This is sampling, not containment:

- **Sampling gap.** Memory allocated between samples is seen up to about
  0.25 s late. A fast allocation can exceed the limit, and use real memory on
  the Mac, before it is killed.
- **Fast-detach escape.** A process that clears `NEBULA_MEMORY_JOB` from its
  environment, starts a new session, and whose parents exit within one sample
  interval is never seen. The same applies to work handed to a daemon outside
  the tree, such as `launchctl`, `open`, or an XPC service.
- **Same-user processes.** The supervisor and workloads run as the same login
  user. A command can signal, inspect or stop the supervisor, and its processes
  are not hidden from the user's other processes. A workload that connects to
  the supervisor's socket is refused.
- **Other users' processes.** An unprivileged watchdog cannot read processes
  that run as another user. A `sudo` or setuid child running as root is neither
  measured nor killed.
