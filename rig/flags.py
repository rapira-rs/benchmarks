"""Snapshot parsing and the flag and void rules of a stage and a cell."""

from dataclasses import dataclass

GENERATOR_BUSY = 85
SERVER_BUSY = 90
# A loader above this busy percent flags loader_busy.
LOADER_BUSY = 70
# A wrk2 thread with a calibration mean more than this percent above the median of the other threads of its loader.
SKEW_PCT = 15
LOG_GROWTH_BYTES = 65536


@dataclass(frozen=True)
class Snapshot:
    """One `box/snapshot.sh` output. `conns` is None on a loader."""

    cpu: tuple[int, int]
    nic: dict[str, int]
    conns: tuple[int, int] | None


def parse_snapshot(text: str) -> Snapshot:
    """Read the cpu, nic, and conns lines of a snapshot."""
    cpu = None
    nic = {}
    conns = None
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "cpu":
            if len(parts) < 3:
                raise ValueError(f"malformed cpu line: {line!r}")
            cpu = (int(parts[1]), int(parts[2]))
        elif parts[0] == "nic":
            if len(parts) < 3:
                raise ValueError(f"malformed nic line: {line!r}")
            nic[parts[1]] = int(parts[2])
        elif parts[0] == "conns":
            if len(parts) < 3:
                raise ValueError(f"malformed conns line: {line!r}")
            conns = (int(parts[1]), int(parts[2]))
    if cpu is None:
        raise ValueError("snapshot has no cpu line")
    return Snapshot(cpu=cpu, nic=nic, conns=conns)


def split_window_snapshot(text: str) -> tuple[str, str]:
    """Split a `box/snapshot.sh window` output into its `# begin` and `# end` snapshot blocks."""
    lines = text.splitlines()
    try:
        begin = lines.index("# begin")
    except ValueError:
        raise ValueError("window snapshot has no '# begin' marker") from None
    try:
        end = lines.index("# end", begin + 1)
    except ValueError:
        raise ValueError("window snapshot has no '# end' marker") from None
    return "\n".join(lines[begin + 1:end]), "\n".join(lines[end + 1:])


def cpu_pct(before: Snapshot, after: Snapshot) -> int:
    """Busy percent over the window. Integer division drops the fraction."""
    busy = after.cpu[0] - before.cpu[0]
    total = after.cpu[1] - before.cpu[1]
    if total <= 0:
        raise ValueError("snapshot cpu total delta is not positive")
    return 100 * busy // total


def nic_delta(before: Snapshot, after: Snapshot) -> dict[str, int]:
    """The NIC drop or allocation-failure counters that increased during the window."""
    delta = {}
    for name, value in after.nic.items():
        change = value - before.nic.get(name, 0)
        if change > 0:
            delta[name] = change
    return delta


def stage_flags(stage: str, server_busy: int, loader_busy: dict[str, int], held: bool) -> dict:
    """Review flags of one stage of the kind `stage`.

    A rate stage that did not hold names the bottleneck. A cap stage that held is not a capacity.
    """
    flags = {}
    if stage == "cap":
        if held:
            flags["not_saturated"] = True
    elif not held and server_busy < SERVER_BUSY:
        if any(busy >= GENERATOR_BUSY for busy in loader_busy.values()):
            flags["generator_bound"] = True
        else:
            flags["server_unsaturated"] = True
    busiest = max(loader_busy.values())
    if busiest > LOADER_BUSY:
        flags["loader_busy"] = busiest
    return flags


def skew_flag(calibration_ms: dict[str, list[float]]) -> dict:
    """Flag the first wrk2 thread that calibrated more than SKEW_PCT above the median of the other threads of its loader."""
    for loader, means in calibration_ms.items():
        if len(means) < 2:
            continue
        means_us = [round(mean * 1000) for mean in means]
        for index, mean_us in enumerate(means_us):
            others = sorted(means_us[:index] + means_us[index + 1:])
            # Twice the median preserves a half microsecond for an even count.
            median_twice_us = others[len(others) // 2] + others[(len(others) - 1) // 2]
            if mean_us * 200 > median_twice_us * (100 + SKEW_PCT):
                return {"loader_skew": {"loader": loader, "thread_ms": means[index], "median_ms": median_twice_us / 2000}}
    return {}


def stage_void(loader_nic: dict[str, dict[str, int]]) -> str | None:
    """The void reason when a loader NIC dropped packets during the stage."""
    for loader, delta in loader_nic.items():
        if delta:
            counter, change = next(iter(delta.items()))
            return f"loader {loader} dropped packets: {counter}={change}"
    return None


def keepalive_flag(before: Snapshot, after: Snapshot, connections: int) -> dict:
    """Flag a server TIME-WAIT growth above the total connection count."""
    if before.conns is None or after.conns is None:
        raise ValueError("snapshot has no conns line")
    delta = after.conns[1] - before.conns[1]
    if delta > connections:
        return {"keepalive_broken": {"time_wait_delta": delta, "connections": connections}}
    return {}


def cell_flags(pids_before: list[int], pids_after: list[int], log_before: int, log_after: int) -> dict:
    """Review flags of one cell from the probes before and after the load."""
    flags = {}
    if sorted(pids_before) != sorted(pids_after):
        flags["worker_churn"] = True
    growth = log_after - log_before
    if growth > LOG_GROWTH_BYTES:
        flags["log_growth"] = growth
    return flags
