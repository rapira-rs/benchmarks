"""Load the target registry and a suite file, and plan the cells of a run."""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

APPS = ("hello", "grpc", "web", "db")
MODES = ("worker", "classic", "dispatcher")
PROTOS = ("http1", "grpc")
MIN_DURATION_S = 15
STAGE_KINDS = ("rate", "cap")
BUILDS = ("base", "new")
ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
RESERVED_ENV_KEYS = frozenset(
    {"BENCH", "DB_HOST", "GRPC_VENDOR", "LLVM_PROFILE_FILE", "OTEL_SINK_PORT", "PHPRC", "PHP_INI_SCAN_DIR", "PORT", "RIG"}
)


class SuiteError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    name: str
    app: str
    mode: str
    proto: str
    start: tuple[str, ...]
    url: str
    expect: str
    body: str | None = None
    script: str | None = None
    probes: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Stage:
    warmup_s: int
    duration_s: int
    # None for the rate stage, which runs one process per server vCPU.
    processes: int | None
    # Target name to the total req/s over all loaders.
    rates: dict[str, int]
    # Optional per-target worker count overrides for I/O-bound workloads.
    workers: dict[str, int] = field(default_factory=dict)

    def workers_for(self, target_name: str, default: int) -> int:
        return self.workers.get(target_name, default)


@dataclass(frozen=True)
class Suite:
    name: str
    rounds: int
    smoke: bool
    connections: dict[str, int]
    grpc_streams: int
    targets: tuple[Target, ...]
    # Exactly the keys of STAGE_KINDS.
    stages: dict[str, Stage]
    # The sha7 of the base build of a CI run. Empty in a suite that CI does not run.
    base: str = ""


@dataclass(frozen=True)
class PlannedCell:
    round_no: int
    build: str
    stage: str
    target: Target

    @property
    def key(self) -> str:
        return f"r{self.round_no}-{self.build}-{self.stage}-{self.target.name}"


def _validate_env(name: str, raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise SuiteError(f"target {name}: env must be a table")
    env: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not ENV_NAME_RE.fullmatch(key):
            raise SuiteError(f"target {name}: invalid env key {key!r}")
        if key in RESERVED_ENV_KEYS:
            raise SuiteError(f"target {name}: env cannot override {key}")
        if not isinstance(value, str):
            raise SuiteError(f"target {name}: env {key} value must be a string")
        env[key] = value
    return env


def _target(name: str, table: dict) -> Target:
    fields = dict(table)
    fields["start"] = tuple(fields.get("start", ()))
    if "env" in fields:
        fields["env"] = _validate_env(name, fields["env"])
    try:
        target = Target(name=name, **fields)
    except TypeError as exc:
        raise SuiteError(f"target {name}: {exc}") from None
    for attr, allowed in (("app", APPS), ("mode", MODES), ("proto", PROTOS)):
        value = getattr(target, attr)
        if value not in allowed:
            raise SuiteError(f"target {name}: unknown {attr} {value}")
    if target.script and target.proto != "http1":
        raise SuiteError(f"target {name}: script requires proto http1")
    if target.probes and target.proto != "http1":
        raise SuiteError(f"target {name}: probes requires proto http1")
    return target


def load_targets(path: Path) -> dict[str, Target]:
    with path.open("rb") as f:
        tables = tomllib.load(f)
    return {name: _target(name, table) for name, table in tables.items()}


def _stage(where: str, kind: str, table: dict, chosen: tuple[Target, ...], connections: dict[str, int], loader_count: int) -> Stage:
    """One [stages.KIND] table of a suite file."""
    at = f"{where}: stages.{kind}"
    if table["duration_s"] < MIN_DURATION_S:
        raise SuiteError(f"{at}: duration_s {table['duration_s']} is under {MIN_DURATION_S}")
    if table["warmup_s"] < 0:
        raise SuiteError(f"{at}: warmup_s {table['warmup_s']} is negative")
    processes = table.get("processes")
    if kind == "rate" and processes is not None:
        raise SuiteError(f"{at}: processes is set; the rate stage runs one process per server vCPU")
    if kind == "cap":
        if processes is None:
            raise SuiteError(f"{at}: processes is missing")
        if processes < 1:
            raise SuiteError(f"{at}: processes {processes} is under 1")
    rates = dict(table["rates"])
    by_name = {target.name: target for target in chosen}
    for target in chosen:
        if target.name not in rates:
            raise SuiteError(f"{at}: no rate for target {target.name}")
    for name, rate in rates.items():
        if name not in by_name:
            raise SuiteError(f"{at}: a rate for {name}, which is not a suite target")
        if rate <= 0:
            raise SuiteError(f"{at}: rate {rate} of target {name} must be positive")
        # Each loader sends its share of the rate.
        if rate % loader_count != 0:
            raise SuiteError(f"{at}: rate {rate} of target {name} is not a multiple of {loader_count} loaders")
        # h2load takes an integer per-connection rate (--rps), so rate must be a positive multiple of gRPC connections.
        if by_name[name].proto == "grpc":
            grpc_conns = connections["grpc"]
            if rate < grpc_conns or rate % grpc_conns != 0:
                raise SuiteError(f"{at}: rate {rate} of gRPC target {name} is not a positive multiple of {grpc_conns} gRPC connections")
    workers = dict(table.get("workers", {}))
    for name, count in workers.items():
        if name not in by_name:
            raise SuiteError(f"{at}: workers for {name}, which is not a suite target")
        if count < 1:
            raise SuiteError(f"{at}: workers {count} of target {name} is under 1")
    return Stage(warmup_s=table["warmup_s"], duration_s=table["duration_s"], processes=processes, rates=rates, workers=workers)


def load_suite(path: Path, targets: dict[str, Target], loader_count: int) -> Suite:
    with path.open("rb") as f:
        doc = tomllib.load(f)
    where = path.name
    if doc["rounds"] < 1:
        raise SuiteError(f"{where}: rounds {doc['rounds']} is under 1")
    if not doc["targets"]:
        raise SuiteError(f"{where}: targets must not be empty")
    seen = set()
    for name in doc["targets"]:
        if name not in targets:
            raise SuiteError(f"{where}: unknown target {name}")
        if name in seen:
            raise SuiteError(f"{where}: target {name} is listed twice")
        seen.add(name)
    chosen = tuple(targets[name] for name in doc["targets"])
    connections = dict(doc["connections"])
    for target in chosen:
        if target.proto not in connections:
            raise SuiteError(f"{where}: no connections for proto {target.proto}")
    # Each loader opens its share of the connections.
    for proto, count in connections.items():
        if count <= 0:
            raise SuiteError(f"{where}: connections {count} of proto {proto} must be positive")
        if count % loader_count != 0:
            raise SuiteError(f"{where}: connections {count} of proto {proto} is not a multiple of {loader_count} loaders")
    if doc["grpc"]["streams"] < 1:
        raise SuiteError(f"{where}: grpc.streams {doc['grpc']['streams']} must be at least 1")
    tables = doc.get("stages", {})
    if sorted(tables) != sorted(STAGE_KINDS):
        raise SuiteError(f"{where}: the stages are {sorted(tables)}; a suite has exactly the stages rate and cap")
    return Suite(
        name=doc["name"],
        rounds=doc["rounds"],
        smoke=doc.get("smoke", False),
        connections=connections,
        grpc_streams=doc["grpc"]["streams"],
        targets=chosen,
        stages={kind: _stage(where, kind, tables[kind], chosen, connections, loader_count) for kind in STAGE_KINDS},
        base=doc.get("base", ""),
    )


def plan_cells(suite: Suite) -> list[PlannedCell]:
    # Round r starts at target index (r - 1) % n and wraps, so every target
    # takes each position once over n rounds. The two cells of a pair run back
    # to back: base first in odd rounds, new first in even rounds. The rate pair
    # of a target runs before its cap pair.
    n = len(suite.targets)
    cells = []
    for round_no in range(1, suite.rounds + 1):
        builds = BUILDS if round_no % 2 else BUILDS[::-1]
        for i in range(n):
            target = suite.targets[(i + round_no - 1) % n]
            for stage in STAGE_KINDS:
                for build in builds:
                    cells.append(PlannedCell(round_no=round_no, build=build, stage=stage, target=target))
    return cells


def suite_has_grpc(suite: Suite) -> bool:
    """True when the suite includes a gRPC target that requires the PHP protobuf runtime."""
    return any(target.app == "grpc" for target in suite.targets)


def suite_has_db(suite: Suite) -> bool:
    """True when the suite includes a database target that requires the PostgreSQL host."""
    return any(target.app == "db" for target in suite.targets)
