"""How much CPU this process may actually use, re-read as it changes.

``os.cpu_count()`` reports the *machine's* processors. Under a container or a
VM that number is frequently a lie: an LXC guest pinned to two cores on a
32-core host still sees 32, and sizing work queues from that is how a home
server ends up thrashing. Every signal the platform offers is consulted and the
smallest one wins.

Linux, which is what this is normally deployed on, has the most to say:

* the CPU affinity mask, which is how an LXC ``cpuset`` appears;
* a cgroup v2 ``cpu.max`` quota, or the v1 ``cfs_quota_us``/``cfs_period_us``
  pair — how Docker's ``--cpus`` and a Proxmox CPU limit are enforced;
* the plain processor count, as the backstop when neither applies.

macOS has no cgroups and no affinity API, so the processor count is already the
true answer there. Windows has no cgroups either, but it does have per-process
affinity masks, which are read through ``GetProcessAffinityMask``. Windows job
objects can additionally impose a CPU *rate* cap, which is not read here — a
Windows container with ``--cpus`` set will be treated as having its full
processor count.

Resolved once per process and then remembered. Re-sizing a container under a
running server is rare enough not to poll for; when it does happen, restarting
picks up the new allocation.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

CGROUP_V2 = Path("/sys/fs/cgroup/cpu.max")
CGROUP_V1_QUOTA = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
CGROUP_V1_PERIOD = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")

#: Filled in on the first call; this does not change while the process runs.
_cached: float | None = None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _to_int(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _cgroup_quota() -> float | None:
    """CPUs permitted by a cgroup quota, or None if there is no ceiling."""
    if raw := _read(CGROUP_V2):
        # "max 100000" means unlimited; "200000 100000" means two CPUs.
        quota_s, _, period_s = raw.partition(" ")
        quota, period = _to_int(quota_s), _to_int(period_s)
        if quota and period and quota > 0 and period > 0:
            return quota / period
        return None

    quota = _to_int(_read(CGROUP_V1_QUOTA))
    period = _to_int(_read(CGROUP_V1_PERIOD))
    # A quota of -1 is v1's way of saying unlimited.
    if quota and period and quota > 0 and period > 0:
        return quota / period
    return None


def _windows_affinity() -> int | None:
    """Processors in this process's affinity mask, on Windows.

    Only covers the process's own processor group, so a machine with more than
    64 logical processors can report just the group it happens to be in. That
    under-counts rather than over-counts, which is the safe direction here.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_mask = ctypes.c_size_t()
        system_mask = ctypes.c_size_t()
        if not kernel32.GetProcessAffinityMask(
            kernel32.GetCurrentProcess(),
            ctypes.byref(process_mask),
            ctypes.byref(system_mask),
        ):
            return None
        return bin(process_mask.value).count("1") or None
    except Exception:  # noqa: BLE001 - a probe must never break startup
        return None


def _affinity() -> int | None:
    """Processors this process is actually scheduled on, where knowable."""
    # Python 3.13+ answers this portably and already honours the affinity mask.
    if counter := getattr(os, "process_cpu_count", None):
        try:
            if count := counter():
                return count
        except Exception:  # noqa: BLE001
            pass

    if getter := getattr(os, "sched_getaffinity", None):  # Linux
        try:
            return len(getter(0)) or None
        except OSError:
            return None

    return _windows_affinity()


def available() -> float:
    """Effective CPUs available to this process, as a possibly fractional count."""
    global _cached
    if _cached is not None:
        return _cached

    counts = [c for c in (_affinity(), os.cpu_count()) if c]
    budget = float(min(counts)) if counts else 1.0
    if (quota := _cgroup_quota()) is not None:
        budget = min(budget, quota)

    # A sub-core quota still runs one job, just slowly; never report zero.
    _cached = max(0.5, budget)
    return _cached
