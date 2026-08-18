"""Is this machine keeping up, or is it thrashing?

Utilisation is the wrong question. A box pinned at 100% CPU with everything
finishing on time is healthy; what hurts is *contention* — work sitting in the
run queue waiting for a core that never comes. Several signals are tried, best
first, and the first one the kernel actually offers is used:

* **PSI**, ``cpu.pressure`` in the cgroup or ``/proc/pressure/cpu``. Linux 4.20+
  reports the share of wall time some task spent stalled waiting on CPU. This is
  precisely the quantity we care about, it is already windowed over ten seconds,
  and inside a cgroup it is scoped to this container rather than the host.
* **cgroup throttling**, ``nr_throttled`` over ``nr_periods`` in ``cpu.stat``.
  When a quota is set, this is direct evidence of hitting the ceiling: the share
  of scheduling periods in which the kernel stopped us early.
* **Load average**, normalised by the CPUs we may use. Crude and slow — a
  one-minute window reacts long after the damage — and under plain Docker it
  reports the *host's* load, not ours. LXC with lxcfs mounted virtualises it
  correctly, which is the common case for this deployment. Last resort.

macOS has only the load average. Windows has none of these, and reports no
pressure at all rather than inventing a number.

Everything returns a 0..1 score where 0 is idle and 1 is badly oversubscribed.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

CGROUP_PSI = Path("/sys/fs/cgroup/cpu.pressure")
SYSTEM_PSI = Path("/proc/pressure/cpu")
CGROUP_STAT = Path("/sys/fs/cgroup/cpu.stat")

#: `some avg10=12.34 avg60=... ` — the share of the last 10s during which at
#: least one task was stalled waiting for CPU.
_SOME_AVG10 = re.compile(r"^some\b.*?\bavg10=([\d.]+)", re.MULTILINE)

#: Previous cpu.stat counters, for turning cumulative totals into a rate.
_last_throttle: tuple[int, int] | None = None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _psi() -> float | None:
    """Share of recent wall time spent stalled waiting for CPU, as 0..1."""
    for path in (CGROUP_PSI, SYSTEM_PSI):
        if match := _SOME_AVG10.search(_read(path)):
            try:
                return min(1.0, float(match.group(1)) / 100.0)
            except ValueError:
                continue
    return None


def _throttling() -> float | None:
    """Share of scheduling periods cut short by the cgroup quota, as 0..1."""
    global _last_throttle
    raw = _read(CGROUP_STAT)
    if not raw:
        return None

    fields = {}
    for line in raw.splitlines():
        key, _, value = line.partition(" ")
        try:
            fields[key] = int(value)
        except ValueError:
            continue
    if "nr_periods" not in fields or "nr_throttled" not in fields:
        return None  # no quota in force, so nothing is being throttled

    periods, throttled = fields["nr_periods"], fields["nr_throttled"]
    previous, _last_throttle = _last_throttle, (periods, throttled)
    if previous is None:
        return None  # need two samples before a rate means anything

    d_periods = periods - previous[0]
    d_throttled = throttled - previous[1]
    if d_periods <= 0:
        return None
    return min(1.0, max(0.0, d_throttled / d_periods))


def _loadavg(cpus: float) -> float | None:
    """One-minute load per available CPU, rescaled so 2x oversubscribed is 1.0."""
    getter = getattr(os, "getloadavg", None)  # absent on Windows
    if getter is None or cpus <= 0:
        return None
    try:
        load = getter()[0]
    except OSError:
        return None
    # At load == cpus the machine is saturated but not necessarily stalling, so
    # that is the zero point; twice that is treated as fully oversubscribed.
    return min(1.0, max(0.0, load / cpus - 1.0))


def sample(cpus: float) -> tuple[float, str]:
    """Current CPU contention as (score 0..1, which signal produced it)."""
    if (value := _psi()) is not None:
        # Throttling is worth folding in even when PSI is available: a cgroup
        # can be capped hard enough that little ever gets far enough to stall.
        throttled = _throttling()
        if throttled is not None and throttled > value:
            return throttled, "cgroup-throttling"
        return value, "psi"
    if (value := _throttling()) is not None:
        return value, "cgroup-throttling"
    if (value := _loadavg(cpus)) is not None:
        return value, "loadavg"
    return 0.0, "unavailable"
