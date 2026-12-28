"""The paired-delta summary of one run: per target and measure, the paired deltas of the new build against the base build."""

import statistics
from fractions import Fraction

MEASURES = ("capacity", "p99", "rss", "pss")

# The stage kind of the cells that give each measure.
MEASURE_STAGE = {"capacity": "cap", "p99": "rate", "rss": "rate", "pss": "rate"}
TRANSPORT_ERROR_KEYS = ("connect", "read", "write", "timeout")
# Capacity cells allow up to 0.1% (1/1000) status errors, for example one cancelled h2load stream at window end.
CAP_STATUS_ERROR_DENOM = 1000


def cap_status_error_exceeded(status_err: int, total_requests: int) -> bool:
    """Return True when status errors exceed 1/1000 of total requests using exact integer math."""
    return status_err > 0 and (total_requests <= 0 or status_err * CAP_STATUS_ERROR_DENOM > total_requests)


def measure_value(measure: str, cell: dict) -> float | None:
    """The number of one ok cell for one measure."""
    if measure == "capacity":
        return cell.get("successful_rps", cell["achieved_rps"])
    if measure == "p99":
        latency = cell["latency_us"]
        return latency["p99"] if latency is not None else None
    if measure == "pss":
        return cell.get("pss_kb")
    return cell["rss_kb"]


def _has_disqualifying_errors(cell: dict) -> bool:
    errors = cell.get("errors") or {}
    if any(errors.get(key, 0) > 0 for key in TRANSPORT_ERROR_KEYS):
        return True
    status_err = errors.get("status", 0)
    if status_err <= 0:
        return False
    if cell["stage"] == "rate":
        return True
    loaders = cell.get("loaders") or []
    if loaders and all(isinstance(loader.get("requests"), int) for loader in loaders):
        return cap_status_error_exceeded(status_err, sum(loader["requests"] for loader in loaders))
    achieved = cell.get("achieved_rps") or 0
    successful = cell.get("successful_rps") or 0
    if achieved <= 0:
        return True
    achieved_frac = Fraction(str(achieved))
    successful_frac = Fraction(str(successful))
    return (achieved_frac - successful_frac) * CAP_STATUS_ERROR_DENOM > achieved_frac


def counts(measure: str, base: dict, new: dict) -> bool:
    """Require available values, no disqualifying errors, and a positive baseline. Only capacity accepts a zero new value."""
    if _has_disqualifying_errors(base) or _has_disqualifying_errors(new):
        return False
    base_value = measure_value(measure, base)
    new_value = measure_value(measure, new)
    if base_value is None or base_value <= 0 or new_value is None:
        return False
    if measure != "capacity" and new_value <= 0:
        return False
    return measure != "p99" or not ("loader_skew" in base["flags"] or "loader_skew" in new["flags"])


def measure_entry(measure: str, pairs: list[tuple[dict, dict]]) -> dict:
    """The entry of one measure over the pairs of one target and one stage kind."""
    counted = [(b, n) for b, n in pairs if counts(measure, b, n)]
    if not counted:
        return {"pairs": 0, "delta_pct": None, "min_pct": None, "max_pct": None, "base": None, "new": None, "flags": []}
    base = [measure_value(measure, b) for b, _ in counted]
    new = [measure_value(measure, n) for _, n in counted]
    deltas = [100.0 * (nv - bv) / bv for bv, nv in zip(base, new)]
    return {
        "pairs": len(counted),
        "delta_pct": statistics.median(deltas),
        "min_pct": min(deltas),
        "max_pct": max(deltas),
        "base": statistics.median(base),
        "new": statistics.median(new),
        "flags": sorted({name for pair in counted for c in pair for name in c["flags"]}),
    }


def summarize(cells: list[dict]) -> dict[str, dict[str, dict]]:
    """One entry per target and measure. A pair is the ok base cell and the ok new cell of one round, target and stage kind."""
    names = []
    builds = {}
    for cell in cells:
        name = cell["target"]["name"]
        if name not in names:
            names.append(name)
        if cell["status"] == "ok":
            builds.setdefault((name, cell["stage"], cell["round"]), {})[cell["build"]] = cell
    return {
        name: {
            measure: measure_entry(measure, [
                (pair["base"], pair["new"])
                for (target, stage, _), pair in builds.items()
                if target == name and stage == MEASURE_STAGE[measure] and "base" in pair and "new" in pair
            ])
            for measure in MEASURES
        }
        for name in names
    }
